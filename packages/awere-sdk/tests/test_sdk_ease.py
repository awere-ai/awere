"""Python SDK authoring and state (docs/reference/api/declarations.md and docs/reference/sdk-state.md)."""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Annotated, Any

import pytest
from engine_support import make, new_engine, restore

import awere_sdk as sdk
from awere_sdk._handler import _in_thread
from awere_sdk._manifest import declarations, manifest_document
from awere_sdk._protocol.errors import ComponentFailure
from awere_sdk._protocol.objects import MemoryObjectBackend
from awere_sdk._schemas import root_of
from awere_sdk._schemas.declarations import kebab
from awere_sdk._wire import host_protocol_1 as wire
from awere_sdk.testing import Driver


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("WorldConfig", "world-config"),
        ("HTTPRequest", "http-request"),
        ("Move2D", "move2-d"),
    ],
)
def test_schema_local_name(name: str, expected: str) -> None:
    assert kebab(name) == expected


def _module(name: str, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    mod = ModuleType(name)
    monkeypatch.setitem(sys.modules, name, mod)
    mod.__dict__["sdk"] = sdk
    return vars(mod)


def test_schema_defaults_and_export_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _module("Sample_Package.schemas", monkeypatch)
    exec(
        """
@sdk.schema
class HTTPRequest(sdk.Struct, name="Root"):
    quantity: int
@sdk.schema(version="2.0")
class Move2D(sdk.Struct, name="Root"):
    amount: int
@sdk.schema(id="sample-package.given")
class Given(sdk.Struct):
    value: int
@sdk.schema(id="sample-package.http-request", version="1.0")
class Explicit(sdk.Struct, name="Root"):
    quantity: int
""",
        module,
    )
    bare, version, identity, explicit = (
        root_of(module[key]) for key in ("HTTPRequest", "Move2D", "Given", "Explicit")
    )
    assert bare is not None and explicit is not None
    assert (bare.id, bare.version) == ("sample-package.http-request", "1.0")
    assert bare.document() == explicit.document()
    assert version is not None
    assert (version.id, version.version) == ("sample-package.move2-d", "2.0")
    assert identity is not None
    assert (identity.id, identity.version) == ("sample-package.given", "1.0")
    with pytest.raises(sdk.SchemaError, match="write id="):
        exec("@sdk.schema\nclass _Private(sdk.Struct): pass", module)
    with pytest.raises(
        sdk.AuthorError, match=r"@sdk.schema \(id sample-package.setup, version 1.0\)"
    ):
        exec("class Setup(sdk.Struct): pass\nsdk.In(Setup)", module)


def test_namespace_precedence_and_late_declarations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    package = _module("sample", monkeypatch)
    inherited = _module("sample.inherited", monkeypatch)
    override = _module("sample.override", monkeypatch)
    exec('sdk.namespace("alice.sample")', package)
    exec('sdk.namespace("bob.sample")', override)
    for scope, expected in [(inherited, "alice.sample"), (override, "bob.sample")]:
        exec("@sdk.schema\nclass Config(sdk.Struct): pass", scope)
        handle = root_of(scope["Config"])
        assert handle is not None and handle.id == f"{expected}.config"
        with pytest.raises(sdk.SchemaError, match="before the first schema root"):
            exec('sdk.namespace("other.sample")', scope)
    late_package = _module("late", monkeypatch)
    child = _module("late.schemas", monkeypatch)
    exec("@sdk.schema\nclass Config(sdk.Struct): pass", child)
    with pytest.raises(sdk.SchemaError, match="before the first schema root"):
        exec('sdk.namespace("late.sample")', late_package)


@pytest.mark.parametrize(
    ("hint", "fix"),
    [
        (Annotated[str, sdk.Min(1)], "sdk.MinLength(1)"),
        (Annotated[int, sdk.MinLength(1)], "sdk.Min "),
    ],
)
def test_constraint_misuse_names_the_applicable_constraint(hint: Any, fix: str) -> None:
    schema = sdk.alias("test.misuse", "1.0", hint)
    with pytest.raises(sdk.SchemaError) as caught:
        schema.document()
    assert fix in str(caught.value)


@sdk.schema(id="test.sdk-ease.config", version="1.0")
class Config(sdk.Struct):
    low: int = 0
    high: int = 10
    note: str | None = None


class Checked(sdk.Component[Config, sdk.FileState]):
    def check_config(self, config: Config) -> None:
        if config.low > config.high:
            raise sdk.Invalid("/low", "must be at most high")

    def initialize(self, ctx: sdk.Context, config: Config) -> sdk.FileState:
        file = ctx.scratch / "saved.txt"
        file.write_text("saved")
        return sdk.FileState(file)

    def restore(
        self,
        ctx: sdk.Context,
        config: Config,
        state: sdk.FileState,
        *,
        previous: Config,
    ) -> sdk.FileState:
        assert state.path.read_text() == "saved"
        return state


def test_driver_and_host_report_config_check_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(sdk.Fail) as rejected:
        Driver(Checked, config=Config(high=-1), workdir=tmp_path)
    assert not (tmp_path / "saved.txt").exists()
    assert str(rejected.value) == "config_check_failed at /low: must be at most high"
    assert rejected.value.diagnosis == {
        "pointer": "/low",
        "message": "must be at most high",
    }

    def initialize() -> None:
        make(Checked(), scratch=tmp_path, config={"high": -1})

    async def inline(function: Callable[[], None]) -> None:
        return function()

    monkeypatch.setattr("asyncio.to_thread", inline)
    with (
        closing(_in_thread(initialize)) as call,
        pytest.raises(ComponentFailure) as failure,
    ):
        call.send(None)
    assert failure.value.code == "config_check_failed"
    assert failure.value.diagnosis == rejected.value.diagnosis


def test_restore_checks_only_the_new_config_before_writing_files(
    tmp_path: Path,
) -> None:
    class Earlier(Checked):
        def check_config(self, config: Config) -> None:
            pass

    storage = MemoryObjectBackend()
    initial = tmp_path / "initial"
    initial.mkdir()
    engine = make(
        Earlier(), config={"low": 2, "high": 1}, scratch=initial, objects=storage
    )
    entries = engine.capture()
    target = tmp_path / "target"
    target.mkdir()
    restored = new_engine(Checked(), objects=storage)
    assert restore(restored, entries, config={"high": -1}, scratch=target) == (
        "config_check_failed at /low: must be at most high"
    )
    assert list(target.iterdir()) == []
    assert (
        restore(restored, entries, config={"low": 2, "high": 3}, scratch=target) is None
    )
    assert (target / "saved.txt").read_text() == "saved"
    with Driver(Checked, config=Config()) as driver:
        snapshot = driver.capture()
        with pytest.raises(sdk.AuthorError, match="config_check_failed"):
            driver.restored(snapshot, config=Config(low=2, high=1))
        assert driver.restored(snapshot, config=Config(low=2)).component.config.low == 2


def test_invalid_can_name_an_omitted_config_field(tmp_path: Path) -> None:
    class NeedsNote(Checked):
        def check_config(self, config: Config) -> None:
            raise sdk.Invalid("/note", "supply a note")

    with pytest.raises(sdk.Fail, match="config_check_failed at /note"):
        make(NeedsNote(), config={}, scratch=tmp_path)


@pytest.mark.parametrize("pointer", ["low", "/low~", "/missing"])
def test_a_bad_config_check_pointer_is_an_author_error(
    pointer: str, tmp_path: Path
) -> None:
    class Bad(Checked):
        def check_config(self, config: Config) -> None:
            raise sdk.Invalid(pointer, "bad pointer")

    with pytest.raises(sdk.AuthorError, match="pointer"):
        make(Bad(), scratch=tmp_path)


@dataclass
class Inner:
    n: int
    enabled: bool = True


class Shape(sdk.Struct):
    n: int
    limit: int = 3


@dataclass
class State:
    shape: Shape = field(default_factory=lambda: Shape(n=3))
    total: int = 99
    items: list[Inner] = field(default_factory=lambda: [Inner(2)])
    outstanding: list[str] = field(default_factory=list)
    status: str = "new"


class Evolves(sdk.Component[Config, State]):
    def initialize(self, ctx: sdk.Context, config: Config) -> State:
        return State()


def _old_entries() -> dict[str, wire.SnapshotEntry]:
    path = Path(__file__).resolve().parents[3] / "spec/vectors/sdk-state-1-fields.json"
    (case,) = json.loads(path.read_bytes())["cases"]
    return {
        name: wire.SnapshotEntryJson.decode(json.dumps(entry).encode())
        for name, entry in case["input"]["entries"].items()
    }


def test_current_snapshot_evolves_additively_and_then_round_trips() -> None:
    engine = new_engine(Evolves())
    assert restore(engine, _old_entries()) is None
    state = engine.component.state
    assert state == State(total=8)
    assert state.items[0].enabled and state.shape.limit == 3
    written = engine.capture()
    second = new_engine(Evolves())
    assert restore(second, written) is None
    assert second.capture() == written
    assert second.component.state.outstanding is not state.outstanding


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ("required", "state_field_missing.*required"),
        ("removed", "state_field_unknown.*total"),
        ("renamed", "keep the old name bound"),
    ],
)
def test_incompatible_state_evolution_is_refused(
    change: str, why: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import dataclasses
    import re

    scope = sys.modules[__name__]
    if change == "renamed":
        monkeypatch.delattr(scope, "State")
    else:
        fields = ["items", "shape", "total"]
        fields = [*fields, "required"] if change == "required" else fields[:-1]
        monkeypatch.setattr(scope, "State", dataclasses.make_dataclass("State", fields))
    assert re.search(why, restore(new_engine(Evolves()), _old_entries()) or "")


class Recorded(sdk.Component[Config, int]):
    restorable = False
    deterministic = True
    timer = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Config) -> int:
        ctx.set_timer(self.timer, after=1)
        return 0

    @timer.handler
    async def on_timer(self, ctx: sdk.TaskContext, event: sdk.TimerEvent) -> None:
        await ctx.sleep(1)
        self.state += 1


def test_restorable_declarations_and_driver() -> None:
    assert manifest_document(Evolves, "test:Evolves")["snapshot"] is True
    assert declarations(Evolves, 10).snapshot is True
    assert manifest_document(Recorded, "test:Recorded")["snapshot"] is False
    assert declarations(Recorded, 10).snapshot is False
    with Driver(Evolves, config=Config()) as source:
        snapshot = source.capture()
    with Driver(Recorded, config=Config()) as driver:
        driver.run()
        assert driver.state == 1
        with pytest.raises(sdk.AuthorError, match="set restorable = True"):
            driver.capture()
        with pytest.raises(sdk.AuthorError, match="set restorable = True"):
            driver.restored(snapshot)
    with pytest.raises(sdk.AuthorError, match="set restorable = True"):
        Driver(Recorded, config=Config(), check_restore=True)


@pytest.mark.parametrize(
    ("declaration", "message"),
    [
        ("restorable = 1", "must be a bool"),
        (
            'restorable = False\n    snapshot_directories = ("save",)',
            "remove snapshot_directories",
        ),
        (
            "restorable = False\n    def snapshot(self): return self.state",
            "remove the override",
        ),
        (
            "restorable = False\n    def restore(self, ctx, config, state, *, previous): return state",
            "remove the override",
        ),
    ],
)
def test_restorable_refuses_conflicting_declarations(
    declaration: str, message: str
) -> None:
    with pytest.raises(sdk.DeclarationError, match=message):
        exec("class Bad(Evolves):\n    " + declaration, {"Evolves": Evolves})


def test_a_root_pointer_message_names_the_root() -> None:
    assert str(sdk.Invalid("", "is inconsistent")) == (
        "config_check_failed at the configuration root: is inconsistent"
    )


@pytest.mark.parametrize("name", ["acme.foo--bar", "acme.foo-", "acme.-foo"])
def test_namespace_obeys_release_name_grammar(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    scope = _module("invalid_namespace", monkeypatch)
    with pytest.raises(sdk.SchemaError, match="requires a release name"):
        exec(f"import awere_sdk as sdk\nsdk.namespace({name!r})", scope)


def test_project_introspection_uses_a_reduced_environment(tmp_path, monkeypatch):
    from awere_sdk._authoring.cli import parser
    from awere_sdk._authoring.project import Project, introspect

    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "example-credential")
    monkeypatch.setenv("PYTHONPATH", "/unused-project-import-path")
    src = tmp_path / "src"
    package = src / "demo"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text(
        "import os\n"
        "assert 'AWS_SECRET_ACCESS_KEY' not in os.environ\n"
        "assert 'PYTHONPATH' not in os.environ\n"
        "assert os.environ.get('PATH')\n"
    )
    project = Project(tmp_path, src, "demo", "demo", "1.0.0", ())
    assert introspect(project, [], "checking the demo project")
    help_text = " ".join(parser().format_help().split())
    assert "import your project's modules, so they run its code." in help_text
