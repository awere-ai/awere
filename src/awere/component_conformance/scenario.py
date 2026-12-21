"""Entry points: a scenario file, a package with a scenario, a run spec in memory.

A component package is a packed directory: its manifest `manifest.json`, its bundle
(`bundle.tar` or `bundle.tar.gz`), and optionally

* `conformance.json`: the scenario;
* `conformance-objects.tar`: the bytes of the scenario's request objects, one member
  `sha256-<hex>` for each (`awere.package.content`).

The scenario (format `awere.conformance-scenario`, version 1, a convention of
this suite; no other version is read) is the author's test. It has two forms. A package
scenario says how to exercise one component alone:

    {
      "format": "awere.conformance-scenario", "version": 1,
      "package": "../pool/sha256-...",       # optional: the package, a path relative to
                                             # this file (default: this file's directory)
      "digest": "sha256:...",                # optional: the package digest, verified
      "config": {...},                       # the instance's configuration
      "injections": [                        # inputs from the framework (S10 10.9)
        {"at": "0", "port": "command", "value": {...}}
      ],
      "requests": [                          # the suite as a requester
        {"at": "0", "port": "question",
         "value": {"q": 1, "image": {"digest": "sha256:...", "size": 67,
                                     "media_type": "image/png"}},
         "object_pointers": ["/image"]}              # the pointers of the objects in `value`
      ],
      "end": "10",                           # logical end, in seconds
      "run_ending": false,                   # the component may end the run
      "dynamic_instances": {"group": "agents",  # optional, only for a component with
                            "max_instances": 2},  # a dynamic-instance request port
      "receivers": ["alice", "bob"],         # optional: receivers of directed outputs
      "deterministic": false                 # a restored host must give the original's
                                             # outputs, also if deterministic: false
    }

A run-spec scenario checks the components of a run spec in that run:

    {"format": "awere.conformance-scenario", "version": 1,
     "run_spec": "run-spec.json",            # a path relative to this file; the spec's
     "deterministic": false}                 # component paths are relative to the spec

A component that declares a dynamic-instance request port (an output of the schema
`awere.dynamic-instances`, S3 3.8) is a manager of dynamic instances: the check declares
a group for it, with the subject as its one manager and a stub instance (a component of
this suite with no ports, which does nothing; see `stub_instance.py`) as its component,
so that the framework answers the subject's `add` with `added` and `remove` with
`removed`, and `add` with `refused` at `max_instances`, exactly as in a run. The default
group is `member`, with `max_instances` 3. A request for another group is
`refused` as `unknown_group`. The scenario's `dynamic_instances` states `group` (a name)
and `max_instances` (an integer of at least 1; absent: 3) when the default does not fit.
`dynamic_instances` is an error for a component without a dynamic-instance request port.

A package scenario wires no plain output port, so a directed output (`ctx.emit(..., to=)`,
S3 3.3 item 5) has nobody to name. `receivers` lists instance names: the check adds an
instance of the stub for each, connected from every plain output port of the subject.
The group's dynamic instances are connected from those ports too, so a World can direct
outputs to the dynamic instances it added. A run-spec
scenario needs neither, because its run spec states the instances and connections.

A scenario never grants credentials. The check grants each declared need of the subject
its own credential id (`credential-1`, `credential-2`, ... in declaration order) and
gives it a random synthetic value; it never reads the environment. A real value is used
only when the checker passes it for that need (`credentials` of `RunOptions`, the
command line's `--credential NEED=ENV`).

Determinism is declared in the scenario only. An injection is a message from the
framework, which a replier cannot answer. A request of `requests` is sent by the suite
as a requester: `check_package` adds an instance, `requester`, to the run (see
`requester.py`) that sends each request at its time on the named request input port of
the component, as a proper request with an id, and receives the replies. The objects of
a request are in the message form (S5 5.7.2): `value` holds the reference
`{digest, size, media_type}` at each place of an object, and `object_pointers` lists the places,
as sorted JSON pointers (RFC 6901, none inside another). The suite reads only the member
`sha256-<hex>` of `conformance-objects.tar` beside the scenario file for each reference,
opening the tar without following a link at any component of the path (a regular file
with one link), requires a member of at most `MAX_OBJECT_BYTES`, and verifies its size
and digest (`awere.package.objects`). An
injection carries no objects. In the development form a request puts `null` at the place
and its `objects` are `{pointer, file, media_type}` with `file` a path below the
scenario's directory; it is read in a development directory and in a scenario file outside
any package, and `awere component pack` converts it to the package form
(`awere.package.scenario.development_scenario`). A request at or after `end` is refused; a request that was not sent
because the run ended first, or that the component has not answered when the run ends,
fails the `run` check; a reply that breaks the reply port's schema fails like any output.

A scenario fault is a `ScenarioFault` (`faults.py`): it carries a code, the JSON pointer
of the faulty member (the request, the object), the reason and the fix.

The check turns a package scenario into a run spec with one instance named `subject`.
A component that needs partners is checked through a run-spec scenario. A component
package carries no schemas: the check resolves the schemas its components reference
from the built-ins and a temporary schema pool, filled from the releases that
`schemas` names (`--schemas DIR`) and from the schema pool of the experiment that
`experiment` names (found by discovery or `-e` on the command line). A schema that both
provide must be the same document (`schema_conflict`).

Each check runs in a temporary experiment directory of its own, which it removes
afterwards: the packages are copied into its component pool and the schemas into its
schema pool, so the pools of an experiment the caller uses are never touched.
"""

from __future__ import annotations

import asyncio
import base64
import os
import re
import tempfile
from collections.abc import Collection, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import TypedDict, Unpack, cast

from awere.attempt.recordings import RecordingObjects
from awere.base import experiment_layout
from awere.base.canonical import JsonValue, canonical_bytes, parse_json_bytes
from awere.base.digest import is_digest, sha256_text
from awere.base.duration import DurationError, parse_duration
from awere.base.filesystem import remove_tree
from awere.base.launch.containment import PEER_LAUNCHER
from awere.base.pointer import escape
from awere.base.refusal import Refused
from awere.base.schema import (
    Schema,
    ValidationError,
    find_objects,
    schema_from_value,
    validate,
)
from awere.base.schema.model import parse_version
from awere.base.versions import RUN_SPEC_FORMAT, RUN_SPEC_FORMAT_VERSION
from awere.component_conformance.checks import (
    Settings,
    run_checks,
    with_work_directory,
)
from awere.component_conformance.report import CHECKS, ComponentReport
from awere.component_conformance.requester import (
    REQUESTER,
    connections,
    write_requester,
)
from awere.component_conformance.stub_instance import (
    DEFAULT_GROUP,
    DEFAULT_MAX_INSTANCES,
    STUB,
    declares_dynamic_instances,
    mirrored,
    plain_outputs,
    write_stub_instance,
)
from awere.localrun.component_pool import (
    COMPONENT_SCHEMA_FIX,
    ComponentPool,
    PackageResolver,
    PoolError,
    schema_content,
)
from awere.localrun.network import NetworkTesting
from awere.localrun.network_testing import prepare_network
from awere.package.inspection import (
    PACK_FIX,
    PackageError,
    is_development,
    package_digest,
    package_files,
)
from awere.package.layout import MANIFEST_FILE, SCENARIO_FILE, development_layout
from awere.package.objects import MAX_TOTAL_BYTES, UnsafeFile, object_file, read_object
from awere.package.scenario import (
    Budget,
    ScenarioFault,
    check_head,
    invalid,
    read_objects,
)
from awere.release.reader import checks_for_schemas, require_valid_schemas
from awere.sandbox.planning import SandboxRequest
from awere.schemas.builtin import builtin_document, builtin_schema
from awere.schemas.pool import SchemaPool, SchemaPoolError
from awere.storage.record_roles import RECORDING_LIST_DOCUMENT, validate_document

SUBJECT = "subject"
"""The name of the instance that `check_package` makes of a package."""
CREDENTIAL_ID_PREFIX = "credential-"
"""The credential ids that a package check grants the subject's needs: the prefix and
the need's position in the manifest, from 1."""

_PACKAGE_MEMBERS = frozenset(
    {
        "format", "version", "package", "digest", "config", "injections", "requests",
        "end", "run_ending", "deterministic", "dynamic_instances", "network", "receivers",

    }
)  # fmt: skip
_RUN_SPEC_MEMBERS = frozenset({"format", "version", "run_spec", "deterministic"})
_GROUP_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]*", re.ASCII)
_RECEIVER_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]*", re.ASCII)
_POOLED = re.compile(r"sha256-([0-9a-f]{64})")
"""The name of a package directory of a component pool."""


def _read(path: Path) -> dict[str, JsonValue]:
    document = parse_json_bytes(path.read_bytes())
    if not isinstance(document, dict):
        raise ValueError(f"{path} is not a JSON object")
    return document


def _read_manifest(
    package: Path, scenario: Mapping[str, JsonValue]
) -> dict[str, JsonValue]:
    """The manifest of the package under test; a manifest that is missing or not a JSON
    object is a fault of the scenario's package, with its pointer."""
    path = package / MANIFEST_FILE
    pointer = "/package" if "package" in scenario else ""
    try:
        return _read(path)
    except (OSError, ValueError) as error:
        raise ScenarioFault(
            "scenario_package_invalid",
            pointer,
            f"the manifest {path} cannot be read: "
            f"{getattr(error, 'strerror', None) or error}",
            f"make `package` name a package or development directory whose"
            f" {MANIFEST_FILE} is a JSON object",
        ) from None


def _read_scenario(path: Path) -> dict[str, JsonValue]:
    """The scenario file as a JSON object (not yet checked)."""
    try:
        document = parse_json_bytes(path.read_bytes())
    except OSError as error:
        raise ScenarioFault(
            "scenario_unreadable",
            None,
            f"the scenario {path} cannot be read: {error.strerror or error}",
            f"name a scenario file, or a package directory that holds {SCENARIO_FILE}",
        ) from None
    except ValueError as error:
        raise ScenarioFault(
            "scenario_unreadable",
            "",
            f"the scenario {path} is not JSON: {error}",
            "write the scenario as one JSON object",
        ) from None
    if not isinstance(document, dict):
        raise ScenarioFault(
            "scenario_unreadable",
            "",
            f"the scenario {path} is not a JSON object",
            "write the scenario as one JSON object",
        )
    return document


def _settings(
    subjects: Sequence[str],
    checks: Collection[str] | None,
    credentials: Mapping[str, str] | None,
    seed: int,
    work: Path,
    timeout: float,
    restore_points: int,
    thorough: bool,
    deterministic: bool,
    requester: str | None,
    requests: int,
    sandbox: SandboxRequest = SandboxRequest(),
    network: NetworkTesting | None = None,
) -> Settings:
    chosen = frozenset(CHECKS if checks is None else checks)
    unknown = chosen - set(CHECKS)
    if unknown:
        raise ValueError(
            f"unknown checks {sorted(unknown)}; the checks are {list(CHECKS)}"
        )
    return Settings(
        subjects=tuple(subjects),
        checks=chosen,
        credentials=credentials or {},
        seed=seed,
        work=work,
        timeout=timeout,
        restore_points=restore_points,
        thorough=thorough,
        deterministic=deterministic,
        requester=requester,
        requests=requests,
        sandbox=sandbox,
        network=network,
    )


class RunOptions(TypedDict, total=False):
    """The options of every entry point (see `check_scenario_file`)."""

    subjects: Sequence[str] | None
    checks: Collection[str] | None
    credentials: Mapping[str, str] | None
    pins: Mapping[str, tuple[str, int]]
    """Loopback destinations for live routes of this check only."""
    test_ca: Path | None
    """Additional upstream PEM certificates for this check only."""
    seed: int
    work: Path | None
    timeout: float
    restore_points: int
    thorough: bool
    schemas: Sequence[Path] | None
    """Releases that supply schemas to the check."""
    experiment: Path | None
    """The project directory whose `.awere/schemas` pool the check also reads."""
    isolation: str | None
    """The isolation override for the subjects (S11 11.3.6, S2 2.13 item 3).
    With no override, use debug for a package scenario and the run spec's own
    levels for a run-spec scenario. Requesters and stubs use the internal
    peer launcher (S5 5.2.1 item 5)."""
    backend: str | None
    """The sandbox backend to use instead of the first available one."""
    allow_environment_mismatch: bool
    """Run a component that declares an image at `debug`, tagged as such."""


def _check_spec(
    spec: Mapping[str, JsonValue],
    root: Path,
    *,
    subjects: Sequence[str] | None = None,
    checks: Collection[str] | None = None,
    credentials: Mapping[str, str] | None = None,
    seed: int = 1,
    work: Path | None = None,
    timeout: float = 900.0,
    restore_points: int = 5,
    thorough: bool = False,
    schemas: Sequence[Path] | None = None,
    experiment: Path | None = None,
    isolation: str | None = None,
    backend: str | None = None,
    allow_environment_mismatch: bool = False,
    pins: Mapping[str, tuple[str, int]] | None = None,
    test_ca: Path | None = None,
) -> ComponentReport:
    """Check the components of a run spec (`awere.run-spec`) in that run.

    Internal: conformance is defined by scenarios, and the public entry points take one.
    The run is not declared deterministic: determinism is declared in a scenario.

    Args:
        spec: the run spec; it must end (`options.end.logical_end` or a `run_ending`
            instance).
        root: the directory that the component paths of the spec are relative to.
        subjects: the instances to check (default: all).
        checks: the checks to run (default: all of `CHECKS`).
        credentials: real values by need name, for the needs the checker chooses; every
            other need gets a random synthetic value. Never scenario data, and never
            read from the environment.
        seed: the same-instant seed if the spec has none.
        work: the experiment directory for the runs, their stores and the component pool
            (default: a temporary one, removed afterwards).
        timeout: seconds per run.
        restore_points: how many boundaries of each instance are restored from.
        thorough: also run with a middle bound for every call.
        schemas: releases for the check's schema pool.
        experiment: a project directory whose schema pool is used as well.
        isolation: the level of every instance, in place of the spec's `options.isolation`.
        backend: the sandbox backend, in place of the first available.
        pins: loopback destinations by route key, for this check's live runs only.
        test_ca: additional upstream PEM certificates, read once for this check.
        allow_environment_mismatch: accept `debug` for a component with an image.
    """
    return _check_run(
        spec, root, None, subjects=subjects, checks=checks, credentials=credentials,
        seed=seed, work=work, timeout=timeout,
        restore_points=restore_points, thorough=thorough, schemas=schemas,
        experiment=experiment, isolation=isolation, backend=backend,
        allow_environment_mismatch=allow_environment_mismatch,
        pins=pins, test_ca=test_ca,
    )  # fmt: skip


def _check_run(
    spec: Mapping[str, JsonValue],
    root: Path,
    requester: str | None,
    requests: int = 0,
    *,
    subjects: Sequence[str] | None = None,
    checks: Collection[str] | None = None,
    credentials: Mapping[str, str] | None = None,
    seed: int = 1,
    work: Path | None = None,
    timeout: float = 900.0,
    restore_points: int = 5,
    thorough: bool = False,
    deterministic: bool = False,
    schemas: Sequence[Path] | None = None,
    experiment: Path | None = None,
    isolation: str | None = None,
    backend: str | None = None,
    allow_environment_mismatch: bool = False,
    pins: Mapping[str, tuple[str, int]] | None = None,
    test_ca: Path | None = None,
    recording_objects: Mapping[str, RecordingObjects] | None = None,
) -> ComponentReport:
    """`_check_spec`, with the scenario's `deterministic`. `requester` names the instance
    of the suite that sends a scenario's requests (on the suite's own host program),
    and `requests` is how many the scenario lists."""
    instances = spec.get("instances")
    if not isinstance(instances, Mapping):
        raise ValueError("the run spec has no instances")
    if isolation is not None:
        # An unknown level is refused when the spec is read, as a run spec's is.
        spec = {
            **spec,
            "options": {
                **cast(Mapping[str, JsonValue], spec.get("options", {})),
                "isolation": isolation,
            },
        }
    sandbox = SandboxRequest(backend, allow_environment_mismatch)
    network = prepare_network(pins or {}, test_ca)
    names = tuple(sorted(instances)) if subjects is None else tuple(subjects)
    _refuse_carried_schemas(spec, root)
    documents = schema_sources(schemas, experiment)

    async def job(directory: Path) -> ComponentReport:
        # The check's own pool, in a directory that it creates and alone removes:
        # `--work` may name an experiment directory, whose `schemas/` is never touched.
        own = Path(tempfile.mkdtemp(prefix=".awere-check-schemas-", dir=directory))
        try:
            pool = SchemaPool(own)
            pool.add(documents, "the schema pool of the check")
            resolver = PackageResolver(
                ComponentPool(directory / "components"), root, pool
            )
            settings = _settings(
                names, checks, credentials, seed, directory, timeout,
                restore_points, thorough, deterministic, requester, requests, sandbox, network,
            )  # fmt: skip
            return await run_checks(
                spec,
                resolver,
                replace(settings, recording_objects=recording_objects or {}),
            )
        finally:
            remove_tree(own)

    return asyncio.run(with_work_directory(work, job))


def _refuse_carried_schemas(spec: Mapping[str, JsonValue], root: Path) -> None:
    """A component package that carries a schema is refused before anything runs."""
    components = spec.get("components")
    for key, reference in components.items() if isinstance(components, Mapping) else ():
        path = reference.get("path") if isinstance(reference, Mapping) else None
        if not isinstance(path, str):
            continue
        directory = root / path
        try:
            found = schema_content(directory) if directory.is_dir() else None
        except PoolError:
            continue  # not a package: planning refuses it with its reason
        if found is not None:
            raise ScenarioFault(
                "component_schema_present",
                None,
                f"the component package {directory} ({key}) carries {found}: a"
                " component package holds no schemas, only {id, version} references",
                COMPONENT_SCHEMA_FIX,
            )


def schema_sources(
    packages: Sequence[Path] | None, experiment: Path | None
) -> list[Schema]:
    """The documents of the check's schema pool: those in the pool of `experiment`,
    then those of the supplied releases, each once.

    Raises:
        ScenarioFault: a release is refused by the schema checks, or two
            sources give different documents for one (id, version)
            (`schema_conflict`).
    """
    found: dict[tuple[str, str], tuple[Schema, str]] = {}

    def add(schema: Schema, where: str) -> None:
        key = (schema.id, str(schema.version))
        known = found.get(key)
        if known is None:
            found[key] = (schema, where)
        elif known[0].digest != schema.digest:
            raise ScenarioFault(
                "schema_conflict",
                None,
                f"{schema.id} {schema.version} is {known[0].digest} in {known[1]} and"
                f" {schema.digest} in {where}: one (id, version) names one document",
                "use one document for the (id, version): give the changed one a new"
                " version",
            )

    if experiment is not None:
        pool = SchemaPool(
            Path(experiment)
            / experiment_layout.AWERE_DIRECTORY
            / experiment_layout.SCHEMAS
        )
        try:
            for entry in pool.entries():
                document = pool.get(entry.id, entry.version)
                assert document is not None
                add(schema_from_value(document), f"the schema pool {pool.directory}")
        except SchemaPoolError as error:
            raise ScenarioFault(error.code, None, error.why, error.fix) from None
    for directory in packages or ():
        try:
            checked = checks_for_schemas(Path(directory))
            require_valid_schemas(checked)
        except Refused as error:
            refusal = error.refusal
            raise ScenarioFault(
                refusal.code, refusal.pointer, refusal.why, refusal.fix
            ) from None
        for schema in checked.schemas():
            add(schema, f"the release {directory}")
    return [schema for schema, _ in found.values()]


def _schema_lookup(documents: Sequence[Schema]) -> dict[tuple[str, str], JsonValue]:
    return {(s.id, str(s.version)): s.document for s in documents}


TICKS_PER_SECOND = 10**9
"""The default timebase: a request is sent at an exact tick only at a time whose
denominator divides it (the planner extends the timebase for the times it knows)."""


def _refuse_credentials(scenario: Mapping[str, JsonValue]) -> None:
    """A scenario is package data: it never chooses which credentials a component gets."""
    if "credentials" in scenario:
        raise invalid(
            "/credentials",
            "a scenario does not grant credentials: the check gives every declared "
            "need a synthetic value, and a real one only when the checker passes it",
            "remove `credentials` from the scenario; to give a need a real value, "
            "run `awere component check` with `--credential NEED=ENV`",
        )


def _check_members(
    scenario: Mapping[str, JsonValue], allowed: frozenset[str], form: str
) -> None:
    for name in scenario:
        if name not in allowed:
            raise invalid(
                f"/{name}",
                f"`{name}` is not a member of {form}; its members are "
                f"{', '.join(sorted(allowed))}",
                f"remove `{name}`"
                + (
                    ""
                    if form == "a package scenario"
                    else " (the run spec itself says what the components do)"
                ),
            )
    flag = scenario.get("deterministic", False)
    if not isinstance(flag, bool):
        raise invalid(
            "/deterministic",
            "the scenario's `deterministic` is not true or false",
            'write "deterministic": true or false',
        )


def _list(value: JsonValue, pointer: str, what: str) -> list[dict[str, JsonValue]]:
    if not isinstance(value, list) or not all(isinstance(i, dict) for i in value):
        raise invalid(
            pointer,
            f"the scenario's {what} are not a list of objects",
            f"write `{what}` as a list of objects",
        )
    return cast(list[dict[str, JsonValue]], value)


def _dynamic_instances(
    scenario: Mapping[str, JsonValue], manifest: Mapping[str, JsonValue]
) -> tuple[str, int] | None:
    """The group of a component with a dynamic-instance request port, as
    `(id, max_instances)` (the scenario's `dynamic_instances`, or the defaults), or None
    for any other component."""
    stated = scenario.get("dynamic_instances")
    if not declares_dynamic_instances(manifest):
        if stated is not None:
            raise invalid(
                "/dynamic_instances",
                "the scenario states `dynamic_instances`, but the component declares "
                "no dynamic-instance request port (an output port of the schema "
                "awere.dynamic-instances)",
                "remove `dynamic_instances`, or declare the port in the component",
            )
        return None
    if stated is None:
        return DEFAULT_GROUP, DEFAULT_MAX_INSTANCES
    if not isinstance(stated, dict) or set(stated) - {"group", "max_instances"}:
        raise invalid(
            "/dynamic_instances",
            "the scenario's `dynamic_instances` is not an object with the members "
            "group and max_instances",
            'write "dynamic_instances": {"group": "agents", "max_instances": 2}',
        )
    group = stated.get("group", DEFAULT_GROUP)
    if not isinstance(group, str) or not _GROUP_NAME.fullmatch(group):
        raise invalid(
            "/dynamic_instances/group",
            "the `group` of `dynamic_instances` is not a name of ASCII letters, "
            "digits, '_' and '-', starting with a letter",
            "write the name that the component puts in its `add` requests",
        )
    max_instances = stated.get("max_instances", DEFAULT_MAX_INSTANCES)
    if type(max_instances) is not int or max_instances < 1:  # noqa: E721
        raise invalid(
            "/dynamic_instances/max_instances",
            "the `max_instances` of `dynamic_instances` is not an integer of at least 1",
            "write the most dynamic instances at once",
        )
    return group, max_instances


def _receivers(
    scenario: Mapping[str, JsonValue], manifest: Mapping[str, JsonValue]
) -> list[str]:
    """The stated `receivers`, each an instance of the stub for directed outputs."""
    stated = scenario.get("receivers", [])
    if not isinstance(stated, list):
        raise invalid(
            "/receivers",
            "the scenario's `receivers` is not a list of instance names",
            'write "receivers": ["alice", "bob"]',
        )
    names: list[str] = []
    for number, name in enumerate(stated):
        pointer = f"/receivers/{number}"
        if not isinstance(name, str) or not _RECEIVER_NAME.fullmatch(name):
            raise invalid(
                pointer,
                f"receiver {number} is not a name of ASCII letters, digits, `_` and"
                " `-` that starts with a letter",
                "name the instance that the component emits to",
            )
        if name in (SUBJECT, REQUESTER, STUB) or name in names:
            raise invalid(
                pointer,
                f"the receiver {name!r} is the name of another instance of the check",
                "give each receiver its own name",
            )
        names.append(name)
    if names and not plain_outputs(manifest):
        raise invalid(
            "/receivers",
            "the scenario states `receivers`, but the component has no plain output"
            " port to direct an output on",
            "remove `receivers`",
        )
    return names


def _requests(
    scenario: Mapping[str, JsonValue],
    manifest: Mapping[str, JsonValue],
    injections: list[dict[str, JsonValue]],
    directory: Path,
    development: bool,
) -> list[dict[str, JsonValue]]:
    """The scenario's `requests`, checked: each is `{at, port, value}` (and `object_pointers`,
    `{at, media_type, data}`, with the value holding the references) on a request input
    port of the component, at a time the requester can keep exactly."""
    ports = manifest.get("ports")
    roles = {
        str(p.get("name")): str(p.get("role", "data"))
        for p in (ports if isinstance(ports, list) else [])
        if isinstance(p, dict) and p.get("direction") == "in"
    }
    for number, injection in enumerate(injections):
        if roles.get(str(injection.get("port"))) == "request":
            raise invalid(
                f"/injections/{number}",
                f"the injection on {injection.get('port')!r} targets a request port, "
                "which a replier cannot answer for a message from the framework",
                "send it as an entry of the scenario's `requests`",
            )
    value = _list(scenario.get("requests", []), "/requests", "requests")
    end_text = str(scenario.get("end", "10"))
    try:
        end = parse_duration(end_text)
    except DurationError as error:
        raise invalid(
            "/end", f"the scenario's `end`: {error}", "write `end` in seconds"
        ) from None
    found: list[dict[str, JsonValue]] = []
    budget = Budget(MAX_TOTAL_BYTES)
    for index, request in enumerate(value):
        where = f"request {index}"
        base = f"/requests/{index}"
        if set(request) - {"object_pointers", "objects"} != {"at", "port", "value"} or {
            "object_pointers",
            "objects",
        } <= set(request):
            raise invalid(
                base,
                f"{where} has the members at, port and value (and objects)",
                "give `at`, `port` and `value`, and `object_pointers` if the value holds objects",
            )
        at, port = request["at"], request["port"]
        try:
            moment = parse_duration(at) if isinstance(at, str) else None
        except DurationError as error:
            raise invalid(
                f"{base}/at",
                f"{where}: {error}",
                'write `at` in seconds, for example "3/2"',
            ) from None
        if moment is None:
            raise invalid(
                f"{base}/at",
                f"{where}: `at` is not a duration written as text",
                'write `at` in seconds as text, for example "3/2"',
            )
        if TICKS_PER_SECOND % moment.denominator:
            raise invalid(
                f"{base}/at",
                f"{where}: `at` {at!r} is not a whole number of nanoseconds, which "
                "the requester needs to send it at that time",
                "use a time with a denominator that divides 10^9",
            )
        if moment >= end:
            raise invalid(
                f"{base}/at",
                f"{where} would never be sent: its `at` {at!r} is at or after the "
                f"scenario's end ({end_text!r})",
                "set `at` before `end`, or a later `end`",
            )
        if roles.get(str(port)) != "request":
            raise invalid(
                f"{base}/port",
                f"{where}: {port!r} is not a request input port of the component",
                "name an input port with the role request",
            )
        entry: dict[str, JsonValue] = {
            "at": str(at),
            "port": str(port),
            "value": request["value"],
        }
        if "object_pointers" in request or "objects" in request:
            objects, entry["value"] = read_objects(
                index, request, directory, development, budget
            )
            entry["objects"] = [
                {
                    "pointer": o.pointer,
                    "media_type": o.media_type,
                    "data": base64.b64encode(o.data).decode("ascii"),
                }
                for o in objects
            ]
        found.append(entry)
    return found


def _component_fault(package: Path) -> tuple[str, str | None] | None:
    """Why `package` is neither a component package nor a development directory, with
    the fix of that fault when it has its own (an unknown file, the objects of a missing
    scenario), or None."""
    try:
        if is_development(package):
            development_layout(package)
        else:
            package_files(package)
    except PackageError as error:
        fix = error.fix
        if fix is None and error.code == "package_entry_unknown":
            fix = (
                "remove the files that the message names, or pack the development"
                f" directory again; {PACK_FIX}"
            )
        return error.why, fix
    except OSError as error:
        return str(error), None
    return None


def _component_problem(package: Path) -> str | None:
    """Why `package` is neither a component package nor a development directory, or
    None."""
    fault = _component_fault(package)
    return None if fault is None else fault[0]


def _is_package(directory: Path) -> bool:
    """Whether `directory` is a package (not a development directory): its scenario's
    request objects are in the package form, with their bytes in
    `conformance-objects.tar`; elsewhere they may name their files."""
    return not is_development(directory) and _component_problem(directory) is None


def _locate_package(scenario: Mapping[str, JsonValue], directory: Path) -> Path:
    """The package that a scenario tests: its `package` (a path from `directory`) or
    `directory` itself, checked against the `digest` of the scenario and against its
    own name when it is a pool directory (`sha256-<hex>`)."""
    named = scenario.get("package")
    pointer = "" if named is None else "/package"
    if named is None:
        package = directory
        fault = _component_fault(package)
        if fault is not None:
            problem, fix = fault
            raise ScenarioFault(
                "scenario_package_invalid",
                "",
                f"the scenario names no `package`, and its directory {directory} is"
                f" neither a component package nor a development directory: {problem}",
                fix
                or 'add "package": "<the package or development directory, a path'
                ' relative to the scenario file>", or put the scenario into the'
                " component's development directory as conformance.json and check"
                " the directory",
            )
    else:
        if not isinstance(named, str) or not named or "\0" in named:
            raise invalid(
                "/package",
                "the scenario's `package` is not a path",
                "write the package directory as a path relative to the scenario file",
            )
        if named.startswith("/"):
            raise invalid(
                "/package",
                f"the scenario's `package` {named!r} is an absolute path",
                "write the package directory as a path relative to the scenario file",
            )
        package = (directory / named).resolve()
        fault = _component_fault(package)
        if fault is not None:
            problem, fix = fault
            raise ScenarioFault(
                "scenario_package_invalid",
                "/package",
                f"{package} is neither a component package nor a development"
                f" directory: {problem}",
                fix
                or "point `package` at the package or development directory, from the"
                f" scenario file; {PACK_FIX}",
            )
    declared = scenario.get("digest")
    if declared is not None and (
        not isinstance(declared, str) or not is_digest(declared)
    ):
        raise invalid(
            "/digest",
            "the scenario's `digest` is not sha256:<64 hex digits>",
            "write the package digest that `awere component check` reports",
        )
    package = package.resolve()
    pooled = _POOLED.fullmatch(package.name)
    if declared is None and pooled is None:
        return package
    try:
        actual = package_digest(package)
    except (PackageError, OSError) as error:
        raise ScenarioFault(
            "scenario_package_invalid",
            pointer,
            f"the digest of the component {package} cannot be taken: {error}",
            getattr(error, "fix", None)
            or "correct the component: a package holds manifest.json, one bundle,"
            " its data parts and its scenario files, regular files only",
        ) from None
    if declared is not None and declared != actual:
        raise ScenarioFault(
            "scenario_package_invalid",
            "/digest",
            f"the package {package} has the digest {actual}, not the {declared} "
            "that the scenario says",
            "check that `package` names the package you mean, or write its digest",
        )
    if pooled is not None and actual != "sha256:" + pooled.group(1):
        raise ScenarioFault(
            "scenario_package_invalid",
            pointer,
            f"the package directory {package.name} has the digest {actual}, so its "
            "name is not its digest: the directory was changed",
            "delete it and install the package again",
        )
    return package


def _prepare(
    package: Path, scenario: Mapping[str, JsonValue], directory: Path, development: bool
) -> tuple[
    dict[str, JsonValue], list[dict[str, JsonValue]], list[dict[str, JsonValue]]
]:
    """The manifest, injections and requests of a package scenario, checked."""
    check_head(scenario)
    _refuse_credentials(scenario)
    _check_members(scenario, _PACKAGE_MEMBERS, "a package scenario")
    manifest = _read_manifest(package, scenario)
    injections = _list(scenario.get("injections", []), "/injections", "injections")
    for number, injection in enumerate(injections):
        if "object_pointers" in injection:
            raise invalid(
                f"/injections/{number}/object_pointers",
                f"injection {number} has `object_pointers`, but an injection is an input from "
                "the framework, which carries no objects (S5 5.7.2, S10 10.9): its "
                "value is plain data",
                "send the objects in an entry of `requests`",
            )
    for name, kind in (("run_ending", bool), ("end", str)):
        if name in scenario and not isinstance(scenario[name], kind):
            raise invalid(
                f"/{name}",
                f"the scenario's `{name}` is not "
                + ("true or false" if kind is bool else "text"),
                f"write `{name}` as "
                + ("true or false" if kind is bool else "seconds as text"),
            )
    _dynamic_instances(scenario, manifest)
    _receivers(scenario, manifest)
    requests = _requests(scenario, manifest, injections, directory, development)
    return manifest, injections, requests


def package_spec(
    package: Path,
    scenario: Mapping[str, JsonValue],
    requester_directory: Path | None = None,
    *,
    directory: Path | None = None,
    stub_directory: Path | None = None,
) -> dict[str, JsonValue]:
    """The run spec of a package and its scenario: one instance, `subject`.

    A scenario with `requests` adds the instance `requester` (see `requester.py`),
    whose package is written into `requester_directory`, which must not exist. A
    component with a dynamic-instance request port gets a group whose stub
    instance (see `stub_instance.py`) is written into `stub_directory`, which must not exist.
    `directory` is where the scenario file is (default: the package), which holds
    `conformance-objects.tar`.
    """
    where = package if directory is None else directory
    development = not _is_package(where)
    manifest, injections, requests = _prepare(package, scenario, where, development)
    return _spec(
        package,
        scenario,
        manifest,
        injections,
        requests,
        requester_directory,
        stub_directory,
    )


def _spec(
    package: Path,
    scenario: Mapping[str, JsonValue],
    manifest: Mapping[str, JsonValue],
    injections: list[dict[str, JsonValue]],
    requests: list[dict[str, JsonValue]],
    requester_directory: Path | None,
    stub_directory: Path | None = None,
) -> dict[str, JsonValue]:
    data = manifest.get("data", {})
    if isinstance(data, Mapping):
        for name, entry in sorted(data.items()):
            if (
                isinstance(entry, Mapping)
                and entry.get("bound") is True
                and entry.get("optional") is not True
            ):
                raise invalid(
                    f"/data/{escape(name)}",
                    f"the required bound data entry {name!r} needs a data binding",
                    "use a run-spec scenario with data_bindings",
                )
    instance: dict[str, JsonValue] = {
        "component": SUBJECT,
        "config": scenario.get("config", {}),
        "run_ending": bool(scenario.get("run_ending", False)),
    }
    declared_needs = manifest.get("credentials")
    needs = [
        need
        for need in (declared_needs if isinstance(declared_needs, list) else [])
        if isinstance(need, dict)
    ]
    # Ids are generated, never derived from need names or taken from the scenario.
    grants = {
        str(need["name"]): f"{CREDENTIAL_ID_PREFIX}{number}"
        for number, need in enumerate(needs, 1)
    }
    instance["credentials"] = dict(grants)
    if any(need.get("use") == "insecure_plaintext" for need in needs):
        # The check's own run: a plaintext need gets its synthetic value (or the one that
        # `--credential` names) even for the role agent, whose real runs need the run
        # spec's allowance (S5 5.9); the rule for real runs is unchanged.
        instance["allow_insecure_credentials"] = True
    options: dict[str, JsonValue] = {
        "end": {"logical_end": str(scenario.get("end", "10"))},
        "injections": [{"instance": SUBJECT, **injection} for injection in injections],
    }
    spec: dict[str, JsonValue] = {
        "format": RUN_SPEC_FORMAT,
        "version": RUN_SPEC_FORMAT_VERSION,
        "credential_identities": {
            grants[str(need["name"])]: {
                "use": need["use"],
                "scope": need.get("scope", need.get("destination")),
            }
            for need in needs
        },
        "components": {SUBJECT: {"path": package.name}},
        "instances": {SUBJECT: instance},
        "connections": [],
        "options": {"isolation": "debug", **options},
    }

    if requests:
        if requester_directory is None:
            raise ValueError(
                "a scenario with requests needs a directory for the requester"
            )
        write_requester(requester_directory, manifest, requests)
        cast(dict[str, JsonValue], spec["components"])[REQUESTER] = {
            "path": str(requester_directory)
        }
        cast(dict[str, JsonValue], spec["instances"])[REQUESTER] = {
            "component": REQUESTER,
            "config": {},
            "launch": {"launcher": PEER_LAUNCHER},
            "isolation": "debug",
        }
        spec["connections"] = connections(manifest, SUBJECT)
    group = _dynamic_instances(scenario, manifest)
    receivers = _receivers(scenario, manifest)
    if group is not None or receivers:
        if stub_directory is None:
            raise ValueError(
                "a component with a dynamic-instance request port or a scenario with"
                " receivers needs a directory for the stub"
            )
        outputs = plain_outputs(manifest)
        write_stub_instance(stub_directory, mirrored(outputs))
        cast(dict[str, JsonValue], spec["components"])[STUB] = {
            "path": str(stub_directory)
        }
    else:
        outputs = []
    names = [str(port["name"]) for port in outputs]
    for receiver in receivers:
        cast(dict[str, JsonValue], spec["instances"])[receiver] = {
            "component": STUB,
            "config": {},
            "launch": {"launcher": PEER_LAUNCHER},
            "isolation": "debug",
        }
        cast(list[JsonValue], spec["connections"]).extend(
            {"from": f"{SUBJECT}.{name}", "to": f"{receiver}.{name}"} for name in names
        )
    if group is not None:
        identifier, max_instances = group
        spec["dynamic_instances"] = [
            {
                "id": identifier,
                "component": STUB,
                "connections": [
                    {"from": f"{SUBJECT}.{name}", "to": f"instance.{name}"}
                    for name in names
                ],
                "max_instances": max_instances,
                "managers": [SUBJECT],
                "launch": {"launcher": PEER_LAUNCHER},
                "isolation": "debug",
            }
        ]
    return spec


def check_package(
    package: Path | str,
    scenario: Mapping[str, JsonValue] | None = None,
    **options: Unpack[RunOptions],
) -> ComponentReport:
    """Check one component, a package or a development directory, exercised by a
    scenario.

    Args:
        package: the package or development directory. It is also where the scenario
            is: a package's `conformance-objects.tar` holds the bytes of the request
            objects, and in a development directory a request object names its file
            below `conformance-objects/`.
        scenario: the scenario (see the module docstring); default: the component's
            `conformance.json`. A scenario given here does not name a `package`.
        **options: the options of `RunOptions`.

    Raises:
        ScenarioFault: the scenario cannot be run; it names the faulty member.
    """
    package = Path(package).resolve()
    _refuse_carried_schemas({"components": {"subject": {"path": "."}}}, package)
    document = _read_scenario(package / SCENARIO_FILE) if scenario is None else scenario
    if "package" in document:
        raise invalid(
            "/package",
            "the scenario of a component names no `package`: the component is the"
            " one it belongs to",
            "remove `package` from the scenario; a scenario that names a package is a"
            " file of its own: check it with `awere component check SCENARIO`",
        )
    return _check_scenario(document, package, options)


def check_scenario(
    scenario: Mapping[str, JsonValue],
    directory: Path | str,
    **options: Unpack[RunOptions],
) -> ComponentReport:
    """Check what an in-memory scenario describes, either form, as `check_scenario_file`
    does for a file. `directory` is where the scenario file would be: `package` and
    `run_spec` are relative to it, and it holds `conformance-objects.tar`.

    Raises:
        ScenarioFault: the scenario cannot be run; it names the faulty member.
    """
    return _check_scenario(scenario, Path(os.path.abspath(directory)), options)


def check_scenario_file(
    path: Path | str, **options: Unpack[RunOptions]
) -> ComponentReport:
    """Check what the scenario file `path` describes: a component (its `package`, or
    its own directory) or a run spec (its `run_spec`). The bytes of request objects
    come from `conformance-objects.tar` beside the file, or, outside a package, from
    the files the objects name.

    Args:
        path: the scenario file.
        **options: the options of `RunOptions`.

    Raises:
        ScenarioFault: the scenario cannot be run; it names the faulty member.
    """
    location = Path(os.path.abspath(path))
    return _check_scenario(_read_scenario(location), location.parent, options)


def _check_options(options: Mapping[str, object]) -> None:
    """Refuse an option that `RunOptions` does not have, `deterministic` with its fix."""
    for name in options:
        if name == "deterministic":
            raise TypeError(
                'determinism is declared in the scenario ("deterministic": true); '
                "the `deterministic` option is gone"
            )
        if name not in RunOptions.__annotations__:
            raise TypeError(f"unexpected option {name!r}")


def _check_scenario(
    scenario: Mapping[str, JsonValue],
    directory: Path,
    options: RunOptions,
) -> ComponentReport:
    _check_options(options)
    check_head(scenario)
    _refuse_credentials(scenario)
    if "run_spec" in scenario:
        return _check_run_spec_form(scenario, directory, options)
    if options.get("subjects"):
        raise ScenarioFault(
            "conformance_unusable",
            None,
            "a package scenario has the one subject, so there is no instance to choose",
            "drop --subject, or check a scenario with a `run_spec` that wires "
            "the instances",
        )
    package = _locate_package(scenario, directory)
    # A request object names its file only outside a package (S2 2.13).
    development = not _is_package(directory)
    with tempfile.TemporaryDirectory(prefix="awere-requester-") as scratch:
        return _check_package(
            package, scenario, directory, development, scratch, options
        )


def _check_run_spec_form(
    scenario: Mapping[str, JsonValue], directory: Path, options: RunOptions
) -> ComponentReport:
    _check_members(scenario, _RUN_SPEC_MEMBERS, "a run-spec scenario")
    named = scenario["run_spec"]
    if (
        not isinstance(named, str)
        or not named
        or "\0" in named
        or named.startswith("/")
    ):
        raise invalid(
            "/run_spec",
            "the scenario's `run_spec` is not a relative path",
            "write the run spec file as a path relative to the scenario file",
        )
    path = (directory / named).resolve()
    try:
        spec = _read(path)
    except (OSError, ValueError) as error:
        raise invalid(
            "/run_spec",
            f"the run spec {path} cannot be read: {getattr(error, 'strerror', None) or error}",
            "point `run_spec` at a run spec file (awere.run-spec), from the scenario file",
        ) from None
    if spec.get("format") != RUN_SPEC_FORMAT:
        raise invalid(
            "/run_spec",
            f"{path} is not a run spec (its format is {spec.get('format')!r})",
            f"point `run_spec` at a file of format {RUN_SPEC_FORMAT}",
        )
    if not isinstance(spec.get("instances"), Mapping):
        raise invalid(
            "/run_spec",
            f"the run spec {path} has no `instances`, so it has no component to check",
            "point `run_spec` at a run spec that declares its instances",
        )
    given = options.copy()
    return _check_run(
        spec,
        path.parent,
        None,
        0,
        deterministic=scenario.get("deterministic") is True,
        **given,
    )


def _pointers(pointers: Sequence[str]) -> str:
    return "[" + ", ".join(repr(p) for p in pointers) + "]" if pointers else "none"


def _check_request_values(
    manifest: Mapping[str, JsonValue],
    requests: Sequence[Mapping[str, JsonValue]],
    schemas: Mapping[tuple[str, str], JsonValue],
) -> None:
    """Refuse a request whose value, with its objects in place, does not conform to the
    schema of its port: that is a fault of the scenario, not of the subject."""
    declared = manifest.get("ports")
    ports = {
        str(p["name"]): p
        for p in (declared if isinstance(declared, list) else [])
        if isinstance(p, dict)
    }
    for index, request in enumerate(requests):
        reference = cast(dict[str, JsonValue], ports[str(request["port"])]["schema"])
        key = (str(reference["id"]), str(reference["version"]))
        try:
            document = builtin_document(key[0], parse_version(key[1]))
        except ValueError:
            continue  # planning reports the malformed reference
        if document is None:
            document = schemas.get(key)
        if document is None:
            continue  # The run reports a schema that cannot be found.
        try:
            schema = schema_from_value(document)
            validate(schema, request["value"])
            found = [at for at, _ in find_objects(schema, request["value"])]
        except ValidationError as error:
            raise ScenarioFault(
                "scenario_request_value_invalid",
                f"/requests/{index}/value",
                f"request {index}: the value (with its objects in place) does not "
                f"conform to the schema {key[0]} {key[1]} of port "
                f"{request['port']!r}: {error}",
                "change the value, or its objects, to what the port's schema says; "
                "this is a fault of the scenario, not of the component",
            ) from None
        listed_objects = request.get("objects")
        listed = sorted(
            str(o["pointer"])
            for o in (listed_objects if isinstance(listed_objects, list) else [])
            if isinstance(o, dict)
        )
        if listed != found:
            raise ScenarioFault(
                "scenario_request_value_invalid",
                f"/requests/{index}/object_pointers",
                f"request {index}: the objects listed are {_pointers(listed)}, but "
                f"the schema {key[0]} {key[1]} of port {request['port']!r} finds "
                f"objects at {_pointers(found)} in the value",
                "list exactly the pointers of the references that stand where the "
                "port's schema declares an object; this is a fault of the scenario, "
                "not of the component",
            )


def _scenario_bodies(
    rows: list[dict[str, JsonValue]], directory: Path, pointer: str, fix: str
) -> dict[str, tuple[Mapping[str, object], bytes]]:
    schema = builtin_schema("awere.replay-list", parse_version("1.0"))
    assert schema is not None
    bodies: dict[str, tuple[Mapping[str, object], bytes]] = {}
    for number, row in enumerate(rows):
        at = f"{pointer}/{number}"
        request = cast(dict[str, JsonValue], row["request"])
        response = row["response"]
        try:
            if response is not None:
                validate(schema, response, "Response")
            reply = cast(dict[str, JsonValue], response)
            for part in (request, reply):
                if part is not None and part["body"] is not None:
                    validate(schema, part["body"], "ObjectRef")
            interval = row["interval"]
            if interval is not None and (
                not isinstance(interval, list)
                or len(interval) != 2
                or any(type(tick) is not int for tick in interval)
            ):
                raise ValueError("the interval must be a pair of integers")
            for key in ("code", "source_execution"):
                if row[key] is not None and not isinstance(row[key], str):
                    raise ValueError(f"{key} must be text or null")
            if reply is not None and "segments" in reply:
                segments = cast(list[int], reply["segments"])
                ref = cast(dict[str, JsonValue] | None, reply["body"])
                size = int(cast(int, ref["size"])) if ref else 0
                if (
                    not segments
                    or segments[0] != 0
                    or segments != sorted(set(segments))
                    or segments[-1] >= size
                ):
                    raise ValueError(
                        "segments must rise from zero within the reply body"
                    )
        except ValueError as error:
            raise invalid(at, str(error), fix) from None
        for part in (request, reply):
            if part is None or part["body"] is None:
                continue
            body = cast(dict[str, JsonValue], part["body"])
            digest = str(body["digest"])
            try:
                if digest in bodies:
                    data = bodies[digest][1]
                else:
                    data = read_object(directory, object_file(digest))
                    if sha256_text(data) != digest:
                        raise UnsafeFile("the bytes do not match the digest")
                if len(data) != body["size"]:
                    raise UnsafeFile("the bytes do not match the size")
            except UnsafeFile as error:
                raise ScenarioFault(
                    "scenario_object_unavailable", at, f"body {digest}: {error}", fix
                ) from None
            bodies[digest] = (body, data)
    return bodies


def _scenario_recordings(
    scenario: Mapping[str, JsonValue],
    manifest: Mapping[str, JsonValue],
    directory: Path,
) -> tuple[dict[str, JsonValue], dict[str, RecordingObjects]]:
    """Read inline fixtures in their authored order and cite their body bytes."""
    fixtures = scenario.get("network", {})
    fix = (
        "write network as {NAME: [EXCHANGE, ...]} for a declared network name, "
        "and put referenced bodies in conformance-objects.tar"
    )
    if not isinstance(fixtures, dict):
        raise invalid("/network", "network must be an object", fix)
    needs = cast(list[dict[str, JsonValue]], manifest.get("network", []))
    declared = {need["name"]: need for need in needs if isinstance(need, dict)}
    routes: dict[str, JsonValue] = {}
    objects = {}
    for name, exchanges in fixtures.items():
        pointer = f"/network/{escape(name)}"
        need = declared.get(name)
        if need is None:
            raise invalid(
                pointer, f"the component declares no network name {name!r}", fix
            )
        if need.get("bound") is True:
            raise invalid(
                pointer,
                "the route needs a binding",
                "use a run-spec scenario with network_bindings",
            )
        try:
            validate_document(RECORDING_LIST_DOCUMENT, exchanges)
        except ValueError as error:
            raise invalid(pointer, f"invalid exchange list: {error}", fix) from None
        rows = cast(list[dict[str, JsonValue]], exchanges)
        bodies = _scenario_bodies(rows, directory, pointer, fix)
        objects[name] = RecordingObjects(canonical_bytes(exchanges), bodies)
        # The scenario supplies the exchanges inline under a stable source id.
        route: dict[str, JsonValue] = {
            "target": {"recording": {"run": "19700101T000000-00000000-conformance"}},
            "duration_source": {"kind": "declared", "duration": "0"},
        }
        schemes = {str(row["authority"]).partition("://")[0] for row in rows}
        if len(schemes) == 1 and schemes <= {"http", "https"}:
            route["scheme"] = schemes.pop()
        routes[name] = route
    return routes, objects


def _check_package(
    package: Path,
    scenario: Mapping[str, JsonValue],
    directory: Path,
    development: bool,
    scratch: str,
    options: RunOptions,
) -> ComponentReport:
    manifest, injections, requests = _prepare(package, scenario, directory, development)
    routes, recordings = _scenario_recordings(scenario, manifest, directory)
    spec = _spec(
        package,
        scenario,
        manifest,
        injections,
        requests,
        Path(scratch) / REQUESTER,
        Path(scratch) / STUB,
    )
    if routes:
        instances = cast(dict[str, dict[str, JsonValue]], spec["instances"])
        instances[SUBJECT]["network"] = sorted(routes)
        spec["network"] = {"routes": routes}
    _check_request_values(
        manifest,
        requests,
        _schema_lookup(
            schema_sources(options.get("schemas"), options.get("experiment"))
        ),
    )
    given = options.copy()
    given["subjects"] = [SUBJECT]
    return _check_run(
        spec,
        package.parent,
        REQUESTER if requests else None,
        len(requests),
        deterministic=scenario.get("deterministic") is True,
        recording_objects=recordings,
        **given,
    )
