"""What the authoring commands learn from a project's code, in a fresh process.

`python -B -P -m awere_sdk._authoring.introspect REQUEST` imports the project's
`<pkg>.schemas`, the modules of the named classes and `conformance.py`, with the
project's `src/` first on the import path, and prints one JSON document: the project's
own schema documents, and for each class its manifest, data entries, scenario
(development form) and the schemas it references. A refusal is printed as
`{"refused": [...]}`. The parent never imports the project's code itself, so one
project's imports cannot supply another's.
"""

from __future__ import annotations

import base64
import contextlib
import importlib
import importlib.util
import json
import re
import sys
from importlib.machinery import PathFinder
from pathlib import Path
from typing import Any

from awere_sdk._authoring.schema_checks import check_schema_namespace
from awere_sdk._component import Component, Image, config_handle
from awere_sdk._declarations import declared_of
from awere_sdk._errors import (
    AuthorError,
    DeclarationError,
    SchemaError,
    SchemaPythonError,
)
from awere_sdk._manifest import manifest_document
from awere_sdk._refusal import Refused
from awere_sdk._scenario import Scenario
from awere_sdk._schemas import Schema, base_of, codec_of, references, root_of
from awere_sdk._schemas.declarations import kebab
from awere_sdk._schemas.export import export_model
from awere_sdk.canonical import JsonValue

ENTRY = re.compile(
    r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*:[A-Za-z_][A-Za-z0-9_]*"
)


class Stop(Exception):
    def __init__(self, code: str, stopped: str, why: str, fix: str) -> None:
        super().__init__(why)
        self.document = {"code": code, "stopped": stopped, "why": why, "fix": fix}


def _import_stop(
    error: Exception, stopped: str, why: str, fix: str, own_packages: set[str]
) -> Stop:
    if isinstance(error, ModuleNotFoundError) and error.name is not None:
        why = f"missing Python module {error.name!r}"
        fix = (
            "check the project's imports and module names in src/"
            if error.name.partition(".")[0] in own_packages
            else "install it in the environment of awere-sdk"
        )
    return Stop("component_import_failed", stopped, why, fix)


def _author_stop(error: AuthorError, stopped: str, *, scenario: bool = False) -> Stop:
    """The refusal of an `AuthorError` raised by the project's code at import: a schema
    class without a form, a value that does not conform, or an invalid declaration.
    Each refusal includes its fix."""
    if isinstance(error, SchemaPythonError):
        return Stop(error.code, stopped, str(error), _schema_fix(error.code))
    if isinstance(error, SchemaError):
        return Stop(
            "scenario_value_invalid" if scenario else "schema_python_invalid",
            stopped,
            str(error),
            "correct the value" if scenario else "correct the schema classes",
        )
    return Stop(
        "component_declaration_invalid",
        stopped,
        str(error),
        error.fix
        if isinstance(error, DeclarationError)
        else "correct the class's declarations (the SDK's component documentation)",
    )


def own_roots(
    package: str, own_packages: set[str]
) -> dict[tuple[str, str], Schema[Any]]:
    """The own schema roots that `<package>.schemas` binds at its top level."""
    name = f"{package}.schemas"
    try:
        module = importlib.import_module(name)
    except ModuleNotFoundError as error:
        if error.name == name:
            return {}
        raise _import_stop(
            error,
            f"importing {name}",
            f"{error!r}",
            "make the module importable with the project's dependencies installed",
            own_packages,
        ) from None
    except AuthorError as error:
        raise _author_stop(error, f"importing {name}") from None
    except Exception as error:  # noqa: BLE001 - the project's import failed
        raise _import_stop(
            error,
            f"importing {name}",
            f"{error!r}",
            "make the module importable with the project's dependencies installed",
            own_packages,
        ) from None
    found: dict[tuple[str, str], Schema[Any]] = {}
    for value in vars(module).values():
        handle = root_of(value)
        if handle is None or handle.source_digest is not None:
            continue
        key = (handle.id, handle.version)
        if key in found and found[key] is not handle:
            raise Stop(
                "schema_python_invalid",
                f"reading {name}",
                f"two roots in {name} are the schema {key[0]} {key[1]}",
                "give each root its own id or version",
            )
        found[key] = handle
    return found


def export(handle: Schema[Any], release_name: str) -> dict[str, JsonValue]:
    stopped = f"exporting the schema {handle.id} {handle.version}"
    try:
        if handle.source_digest is None:
            check_schema_namespace(handle, release_name, stopped)
            document = export_model(handle, lint_patterns=True).document
        else:
            document = handle.document()
    except Refused as error:
        (problem,) = error.refusals
        raise Stop(problem.code, problem.stopped, problem.why, problem.fix) from None
    except SchemaPythonError as error:
        raise Stop(error.code, stopped, str(error), _schema_fix(error.code)) from None
    except AuthorError as error:
        raise Stop(
            "schema_python_invalid", stopped, str(error), _schema_fix("")
        ) from None
    if not handle.id.startswith(release_name + "."):
        raise Stop(
            "schema_id_outside_release",
            stopped,
            f"the id {handle.id} does not start with the release name {release_name}.",
            f"name the schema {release_name}.<name> or change [tool.awere-sdk] name",
        )
    return document


def _schema_fix(code: str) -> str:
    if code == "schema_name_clash":
        return "give one of the two classes name= (or rename it)"
    return "use a form that the schema language has (the SDK's schema documentation)"


def _inside_source(
    module_name: str, origin: str | None, source: Path, stopped: str
) -> None:
    """Refuse an entry module that is not a file of the project's `src/`: pack copies
    only `src/` into the bundle, so the host would not find it."""
    path = None if origin is None else Path(origin).resolve()
    if path is None or source not in path.parents:
        raise Stop(
            "entry_invalid",
            stopped,
            f"the module {module_name} is {path or 'not a file'}, outside the"
            f" project's {source}",
            "name a module of the project's src/ (a package installed in the"
            " environment is not in the bundle)",
        )


def _with_supplied_image(
    manifest: dict[str, Any], request: dict[str, Any], entry: str, stopped: str
) -> dict[str, Any]:
    """The manifest with the image that the project or `pack --image` supplies. The
    class may declare the same image; another one is a conflict."""
    digest = request.get("image")
    reference = request.get("image_reference")
    if digest is None and reference is None:
        return manifest
    declared = manifest.get("image")
    if declared is None and digest is None:
        raise Stop(
            "component_declaration_invalid",
            stopped,
            "an image reference is supplied without an image digest",
            "supply the digest too ([tool.awere-sdk] image, or --image), or declare"
            " the image on the class",
        )
    held: dict[str, Any] = declared or {}
    try:
        supplied = Image(
            digest if digest is not None else held["digest"],
            reference=reference if reference is not None else held.get("reference"),
        )
    except AuthorError as error:
        raise Stop(
            "component_declaration_invalid",
            stopped,
            str(error),
            "correct the supplied image",
        ) from None
    if declared is not None:
        for member, value in (("digest", digest), ("reference", reference)):
            if value is not None and declared.get(member, value) != value:
                raise Stop(
                    "component_declaration_invalid",
                    stopped,
                    f"{entry} declares the image {member} {declared[member]} and the"
                    f" project supplies {value}",
                    "declare the image in one place, or make both the same",
                )
    return {**manifest, "image": supplied.document()}


def load_class(
    entry: str, source: Path, own_packages: set[str]
) -> type[Component[Any, Any]]:
    stopped = f"loading {entry}"
    if ENTRY.fullmatch(entry) is None:
        raise Stop(
            "entry_invalid",
            stopped,
            f"{entry!r} is not MODULE:CLASS",
            "name the class as module.path:ClassName, the module relative to src/",
        )
    module_name, _, class_name = entry.partition(":")
    try:
        module = importlib.import_module(module_name)
    except AuthorError as error:
        raise _author_stop(error, stopped) from None
    except Exception as error:  # noqa: BLE001 - the project's import failed
        raise _import_stop(
            error,
            stopped,
            f"importing {module_name}: {error!r}",
            f"make {module_name} importable with the project's dependencies installed",
            own_packages,
        ) from None
    found = getattr(module, class_name, None)
    if not (
        isinstance(found, type)
        and issubclass(found, Component)
        and found is not Component
        and found.__module__ == module_name
    ):
        raise Stop(
            "component_class_not_found",
            stopped,
            f"{entry} is not an sdk.Component class defined in {module_name}",
            "name a subclass of awere_sdk.Component defined in that module",
        )
    _inside_source(module_name, getattr(module, "__file__", None), source, stopped)
    return found


def scenarios(path: Path | None, own_packages: set[str]) -> dict[type, Scenario[Any]]:
    if path is None or not path.is_file():
        return {}
    spec = importlib.util.spec_from_file_location("_awere_conformance", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except AuthorError as error:
        raise _author_stop(error, f"loading {path}", scenario=True) from None
    except Exception as error:  # noqa: BLE001 - the project's code
        raise _import_stop(
            error,
            f"loading {path}",
            f"{error!r}",
            "make conformance.py importable",
            own_packages,
        ) from None
    found: dict[type, Scenario[Any]] = {}
    for value in vars(module).values():
        items = value if isinstance(value, (list, tuple)) else [value]
        for item in items:
            if not isinstance(item, Scenario):
                continue
            if item.component in found and found[item.component] is not item:
                raise Stop(
                    "scenario_ambiguous",
                    f"reading {path}",
                    f"two scenarios exercise {item.component.__qualname__}",
                    "keep one scenario per component class",
                )
            found[item.component] = item
    return found


def _check_module(name: str, source: Path, *, optional: bool = False) -> bool:
    """Check each parent without executing it, before scenarios or schemas run."""
    search = sys.path
    prefix = []
    for part in name.split("."):
        prefix.append(part)
        current = ".".join(prefix)
        spec = PathFinder.find_spec(current, search)
        if spec is None and optional and current == name:
            return False
        if spec is None:
            raise Stop(
                "component_import_failed",
                f"loading {name}",
                f"missing Python module {current!r}",
                "check the project's imports and module names in src/",
            )
        locations = list(spec.submodule_search_locations or ())
        if spec.origin is None and locations:
            for location in locations:
                _inside_source(current, location, source, f"loading {name}")
        else:
            _inside_source(current, spec.origin, source, f"loading {name}")
        if current in sys.modules:
            _inside_source(
                current,
                vars(sys.modules[current]).get("__file__"),
                source,
                f"loading {name}",
            )
        search = locations
    return True


def describe(request: dict[str, Any]) -> dict[str, Any]:
    package = request["package"]
    release_name = request["release_name"]
    source = Path(request["src"]).resolve()
    own_packages = {package}
    if source.is_dir():
        own_packages.update(
            path.stem if path.suffix == ".py" else path.name
            for path in source.iterdir()
            if path.is_dir() or path.suffix == ".py"
        )
    entries: list[str] = request["entries"]
    for entry in entries:
        if ENTRY.fullmatch(entry):
            _check_module(entry.partition(":")[0], source)
    own = (
        own_roots(package, own_packages)
        if _check_module(f"{package}.schemas", source, optional=True)
        else {}
    )
    documents = [export(handle, release_name) for handle in own.values()]
    defaulted = {
        f"{handle.id}/{handle.version}.json": handle.root.__name__
        for handle in own.values()
        if handle._default_version and isinstance(handle.root, type)
    }
    own_handles = {id(handle) for handle in own.values()}
    conformance = request.get("conformance")
    # A schemas-only release has no components whose scenarios need to load.
    by_class = (
        scenarios(None if conformance is None else Path(conformance), own_packages)
        if entries
        else {}
    )
    components = []
    names: dict[str, str] = {}
    for entry in dict.fromkeys(entries):
        cls = load_class(entry, source, own_packages)
        name = kebab(cls.__name__)
        if name in names and names[name] != entry:
            raise Stop(
                "component_declaration_invalid",
                f"packing {names[name]} and {entry}",
                f"both classes get the package name {name}",
                "pack them with separate commands (-o DIR for each), or rename one",
            )
        names[name] = entry
        stopped = f"deriving the manifest of {entry}"
        try:
            manifest = manifest_document(cls, entry)
        except AuthorError as error:
            raise Stop(
                "component_declaration_invalid",
                stopped,
                str(error),
                "correct the class's declarations",
            ) from None
        manifest = _with_supplied_image(manifest, request, entry, stopped)
        declared = declared_of(cls)
        handles = [port.schema for port in declared.ports.values()]
        config = config_handle(cls)
        assert config is not None
        handles.append(config)
        external: set[tuple[str, str, str]] = set()
        for handle in handles:
            base = base_of(handle)
            if handle.source_digest is not None:
                try:
                    exported = handle.digest
                except AuthorError as error:
                    raise _author_stop(error, stopped) from None
                if exported != handle.source_digest:
                    raise Stop(
                        "schema_conflict",
                        stopped,
                        f"the generated module of {handle.id} {handle.version}"
                        f" ({handle.module}) was edited: its classes export the"
                        f" digest {exported}, and it was generated from"
                        f" {handle.source_digest}",
                        "a generated module is never edited; run `awere-sdk schema"
                        " sync` to write it again",
                    )
                external.add((handle.id, handle.version, handle.source_digest))
            elif id(base) not in own_handles:  # a JSON view is its base
                raise Stop(
                    "schema_outside_schemas_module",
                    stopped,
                    f"{entry} uses the schema {handle.id} {handle.version}, which"
                    f" {package}.schemas does not bind (it is defined in"
                    f" {handle.module})",
                    f"define the project's own schemas in {package}.schemas, or import"
                    " them there",
                )
        scenario = by_class.get(cls)
        body: dict[str, Any] = {
            "entry": entry,
            "name": name,
            "manifest": manifest,
            "data": sorted(declared.data),
            "external": sorted(external),
            "scenario": None,
            "objects": {},
            "values": [],
        }
        if scenario is not None:
            body.update(scenario_body(entry, scenario, config, declared))
        components.append(body)
    return {
        "own": documents,
        "components": components,
        "defaulted_versions": defaulted,
    }


def scenario_body(
    entry: str, scenario: Scenario[Any], config: Schema[Any], declared: Any
) -> dict[str, Any]:
    stopped = f"writing the scenario of {entry}"
    try:
        document, objects = scenario.document(config)
    except AuthorError as error:
        code = (
            "scenario_injection_object"
            if "injections carry no objects" in str(error)
            else "scenario_value_invalid"
        )
        raise Stop(
            code,
            stopped,
            str(error),
            "correct the value in conformance.py"
            if code == "scenario_value_invalid"
            else "send an object as a request, or leave it out",
        ) from None
    values: list[dict[str, Any]] = [
        {
            "id": config.id,
            "version": config.version,
            "value": references(codec_of(config).to_value(scenario.config)),
            "what": "the config",
        }
    ]
    for kind, items in (
        ("injection", scenario.injections),
        ("request", scenario.requests),
    ):
        for index, item in enumerate(items):
            port = declared.ports[item.port.name]
            values.append(
                {
                    "id": port.schema.id,
                    "version": port.schema.version,
                    "value": references(codec_of(port.schema).to_value(item.value)),
                    "what": f"{kind} {index} on {port.name}",
                }
            )
    return {
        "scenario": document,
        "objects": {
            name: base64.b64encode(data).decode("ascii")
            for name, data in objects.items()
        },
        "values": values,
    }


def main() -> int:
    request = json.loads(sys.argv[1])
    sys.dont_write_bytecode = True
    sys.path.insert(0, request["src"])
    try:
        with contextlib.redirect_stdout(sys.stderr):
            result: dict[str, Any] = describe(request)
    except Stop as stop:
        result = {"refused": [stop.document]}
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
