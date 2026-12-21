"""The entry must resolve inside the launched bundle (S2 2.3, S5 5.2.2 item 3).

The package digest covers the package's bundle only, and the host is launched in the
directory where the bundle was unpacked. A host that imports the entry's module from
elsewhere on its import path (for example an installed copy of the same name) runs code
that the digest does not cover.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from awere_sdk._launch.entry import entry_module_problem

from awere.base.launch.bootstrap import Bootstrap, Connection
from awere.localrun.plan import plan_run
from tests.support.packing import sdk_runtime_entries
from tests.support.sdk_examples import ROOT, local_resolver

COMPONENT = """\
import awere_sdk as sdk

Anything = sdk.alias("test.any", "1.0", sdk.JsonValue)


class C(sdk.Component[Anything, None]):
    lookahead = "1/10"
    deterministic = True

    inp = sdk.In(Anything, name="in")
    out = sdk.Out(Anything)

    def initialize(self, ctx, config):
        return None

    @inp.handler
    def handle(self, ctx, input):
        pass
"""
PACKAGE = "shadowed_pkg"


def _write(
    directory: Path, entry: str, module: Path, *, sdk_runtime: bool = False
) -> None:
    """A package at `directory` with the module file `module` (relative), a decoy
    manifest (no host reads it) and, with `sdk_runtime`, the SDK and the launcher of a
    packed bundle."""
    from tests.support.lock_fixtures import manifest, port

    (directory / module).parent.mkdir(parents=True, exist_ok=True)
    document = manifest(
        [port("in", "in"), port("out", "out")], entry=entry, snapshot=False
    )
    (directory / module).write_text(COMPONENT)
    (directory / "manifest.json").write_text(json.dumps(document))
    if sdk_runtime:
        for item in sdk_runtime_entries():
            target = directory / item.path
            target.parent.mkdir(parents=True, exist_ok=True)
            assert isinstance(item.source, bytes)
            target.write_bytes(item.source)
            if item.executable:
                target.chmod(0o755)


_LOAD = """\
import json, sys
from pathlib import Path
{setup}
from awere_sdk._load import ComponentLoadError, load_component
try:
    loaded = load_component(sys.argv[1], bundle=Path(sys.argv[2]))
except ComponentLoadError as error:
    print(json.dumps({{"error": str(error)}}))
else:
    print(json.dumps({{"root": str(loaded.root), "manifest": loaded.manifest,
                       "path0": sys.path[0]}}))
"""


def _load(launched: Path, entry: str, setup: str = "") -> dict[str, object]:
    """`load_component(entry, bundle=launched)` in the bundle's own interpreter setup
    (the bundle first on the import path, as its `awere-host` launcher makes it); the
    SDK runtime has to be in `launched`. Return what it loaded, or `{"error": text}`."""
    environment = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    environment["PYTHONPATH"] = str(launched)
    done = subprocess.run(
        [
            sys.executable,
            "-B",
            "-P",
            "-c",
            _LOAD.format(setup=setup),
            entry,
            str(launched),
        ],
        capture_output=True,
        text=True,
        timeout=60,
        env=environment,
    )
    assert done.returncode == 0, done.stderr
    result: dict[str, object] = json.loads(done.stdout.strip().splitlines()[-1])
    return result


def _repro(tmp_path: Path, entry: str) -> tuple[Path, Path]:
    """A launched package `src/<PACKAGE>/` whose entry names `<PACKAGE>.component`, and
    an "installed" copy of the whole source tree elsewhere on the import path."""
    launched = tmp_path / "src" / PACKAGE
    installed = tmp_path / "installed"
    _write(launched, entry, Path("component.py"), sdk_runtime=True)
    _write(installed, entry, Path(PACKAGE) / "component.py")
    # An installed copy: the package directory and the manifest at the source root.
    return launched, installed


def _bootstrap_file(directory: Path, package: Path, entry: str) -> Path:
    path = directory / "bootstrap.json"
    path.write_text(
        json.dumps(
            Bootstrap(
                12,
                0,
                0,
                Connection("unix", path=str(directory / "none.sock")),
                1 << 20,
                "i",
                entry,
                10**9,
                str(package),
            ).to_document()
        )
    )
    return path


def _document(package: Path) -> dict[str, object]:
    return Bootstrap(
        12,
        0,
        0,
        Connection("unix", path="x"),
        1 << 20,
        "i",
        "component:C",
        10,
        str(package),
    ).to_document()


def _host(
    launched: Path, bootstrap: Path, pythonpath: list[Path]
) -> subprocess.CompletedProcess[str]:
    """Run the `awere-host` launcher of the package `launched`, as the framework does."""
    environment = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    if pythonpath:
        environment["PYTHONPATH"] = os.pathsep.join(str(p) for p in pythonpath)
    return subprocess.run(
        [str(launched / "awere-host"), str(bootstrap)],
        capture_output=True,
        text=True,
        timeout=60,
        env=environment,
    )


def test_the_host_refuses_an_entry_that_resolves_outside_the_package_directory(
    tmp_path: Path,
) -> None:
    launched, installed = _repro(tmp_path, f"{PACKAGE}.component:C")
    bootstrap = _bootstrap_file(tmp_path, launched, f"{PACKAGE}.component:C")
    done = _host(launched, bootstrap, [installed])
    assert done.returncode == 2
    assert str(launched) in done.stderr and "does not resolve inside" in done.stderr
    assert "component:" in done.stderr  # the fix names the right entry form


def test_the_host_takes_the_package_from_the_bootstrap_not_from_pythonpath(
    tmp_path: Path,
) -> None:
    """With no `PYTHONPATH` entry that holds the manifest (or a checkout of the SDK
    first), the host still knows the launched package: the bootstrap file names it."""
    launched, installed = _repro(tmp_path, f"{PACKAGE}.component:C")
    bootstrap = _bootstrap_file(tmp_path, launched, f"{PACKAGE}.component:C")
    for path in ([], [installed], [installed, launched]):
        done = _host(launched, bootstrap, path)
        assert done.returncode == 2 and "does not resolve inside" in done.stderr
        assert str(launched) in done.stderr
    # A correct package is found without any PYTHONPATH: the host gets past loading
    # to the connection, which does not exist here (not exit 2, the load refusal).
    correct = tmp_path / "correct"
    _write(correct, "component:C", Path("component.py"), sdk_runtime=True)
    (tmp_path / "x").mkdir()
    done = _host(correct, _bootstrap_file(tmp_path / "x", correct, "component:C"), [])
    assert "does not resolve" not in done.stderr and "awere host:" not in done.stderr
    assert done.returncode != 2 and "sock.connect" in done.stderr


def test_the_host_refuses_a_bootstrap_of_an_older_version_clearly(
    tmp_path: Path,
) -> None:
    launched, _ = _repro(tmp_path, "component:C")
    document = _document(launched)
    for member in ("format", "version", "bundle"):
        del document[member]
    bootstrap = tmp_path / "old.json"
    bootstrap.write_text(json.dumps(document))
    done = _host(launched, bootstrap, [])
    assert done.returncode == 2
    assert (
        "not an awere.bootstrap document" in done.stderr
        and "awere.bootstrap" in done.stderr
    )


def test_loading_refuses_an_entry_module_that_python_finds_elsewhere(
    tmp_path: Path,
) -> None:
    launched, installed = _repro(tmp_path, f"{PACKAGE}.component:C")
    # The static check would refuse first; make the launched package look right so
    # that only the check after the import can catch the shadowing module.
    (launched / PACKAGE).mkdir()
    (launched / PACKAGE / "component.py").write_text(COMPONENT)
    setup = (
        "from types import ModuleType\n"
        "from awere_sdk import Component\n"
        f"shadow = ModuleType({f'{PACKAGE}.component'!r})\n"
        f"shadow.__file__ = {str(installed / PACKAGE / 'component.py')!r}\n"
        "shadow.C = type('C', (Component,), {})\n"
        f"sys.modules[{f'{PACKAGE}.component'!r}] = shadow\n"
        f"sys.modules[{PACKAGE!r}] = ModuleType({PACKAGE!r})\n"
    )
    loaded = _load(launched, f"{PACKAGE}.component:C", setup)
    assert "outside the launched bundle" in str(loaded["error"])


def test_a_manifest_outside_the_bundle_is_never_read(tmp_path: Path) -> None:
    """The manifest lies beside the bundle, not in it: the SDK host derives it from
    the component class, and the framework checks what `hello` restates against the
    locked manifest. A manifest file above the bundle is not read (it once was the
    package's, which the digest did not cover)."""
    launched = tmp_path / "pkg"
    _write(launched, "comp:C", Path("comp.py"), sdk_runtime=True)
    document = json.loads((launched / "manifest.json").read_text())
    (launched / "manifest.json").unlink()
    document["lookahead"] = "1/2"  # a manifest ABOVE the bundle, saying otherwise
    (tmp_path / "manifest.json").write_text(json.dumps(document))
    loaded = _load(launched, "comp:C")
    manifest = loaded["manifest"]
    assert isinstance(manifest, dict)
    assert loaded["root"] == str(launched.resolve())
    assert manifest["lookahead"] == "1/10" and manifest["entry"] == "comp:C"


def test_a_manifest_inside_the_bundle_is_never_read_either(
    tmp_path: Path,
) -> None:
    """Neither the bundle's root nor a nested `manifest.json` (a vendored package's)
    is the manifest of the launched component: the class declares it."""
    launched = tmp_path / "pkg"
    _write(launched, "sub.comp:C", Path("sub") / "comp.py", sdk_runtime=True)
    (launched / "sub" / "__init__.py").write_text("")
    nested = json.loads((launched / "manifest.json").read_text())
    nested["entry"] = "other:C"
    nested["lookahead"] = "1/2"
    (launched / "sub" / "manifest.json").write_text(json.dumps(nested))
    (launched / "manifest.json").write_text(json.dumps(nested))
    loaded = _load(launched, "sub.comp:C")
    manifest = loaded["manifest"]
    assert isinstance(manifest, dict)
    assert loaded["root"] == str(launched.resolve())
    assert manifest["entry"] == "sub.comp:C" and manifest["lookahead"] == "1/10"


def test_a_correct_package_runs_and_is_never_shadowed(tmp_path: Path) -> None:
    launched = tmp_path / "pkg"
    _write(launched, "comp:C", Path("comp.py"), sdk_runtime=True)
    other = tmp_path / "other"
    _write(other, "comp:C", Path("comp.py"))
    (other / "comp.py").write_text("raise RuntimeError('the shadow ran')\n")
    # Earlier on the path than a PYTHONPATH entry:
    loaded = _load(launched, "comp:C", f"sys.path.insert(0, {str(other)!r})")
    assert loaded["root"] == str(launched.resolve())
    assert loaded["path0"] == str(launched.resolve())


def test_a_package_directory_with_an_entry_in_a_package_loads(tmp_path: Path) -> None:
    launched = tmp_path / "src"
    _write(
        launched,
        f"{PACKAGE}.component:C",
        Path(PACKAGE) / "component.py",
        sdk_runtime=True,
    )
    loaded = _load(launched, f"{PACKAGE}.component:C")
    manifest = loaded["manifest"]
    assert isinstance(manifest, dict)
    assert manifest["entry"] == f"{PACKAGE}.component:C"


@pytest.mark.parametrize(
    ("entry", "files", "ok"),
    [
        ("component:C", ["component.py"], True),
        ("component:C", ["component/__init__.py"], True),
        ("a.b:C", ["a/b.py"], True),
        ("a.b:C", ["a/b/__init__.py"], True),
        ("a.b:C", ["b.py"], False),
        ("a.b:C", [], False),
        ("a.b:C", ["a.py"], False),
    ],
)
def test_the_static_check_maps_the_entry_to_a_file(
    tmp_path: Path, entry: str, files: list[str], ok: bool
) -> None:
    for name in files:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("")
    problem = entry_module_problem(entry, tmp_path)
    assert (problem is None) == ok
    if problem is not None:
        assert str(tmp_path) in problem


def _spawner_plan(tmp_path: Path, entry: str):  # type: ignore[no-untyped-def]
    package = tmp_path / "spawner"
    shutil.copytree(ROOT / "spawner", package)
    document = json.loads((package / "manifest.json").read_text())
    document["entry"] = entry
    (package / "manifest.json").write_text(json.dumps(document))
    spec = {
        "format": "awere.run-spec",
        "version": 1,
        "components": {"s": {"path": "spawner"}},
        "instances": {
            "world": {"component": "s", "config": {}, "launch": {"launcher": "local"}}
        },
        "options": {"isolation": "debug", "end": {"logical_end": "1"}},
    }
    return plan_run(spec, local_resolver(tmp_path), seed=1)


def test_planning_takes_the_entry_as_opaque_and_leaves_the_check_to_the_host(
    tmp_path: Path,
) -> None:
    """`entry` is a string for the host program (S2 2.3): planning no longer maps it
    to a file; the SDK host refuses one that resolves outside the package."""
    planned = _spawner_plan(tmp_path, "awere_spawner.spawner:Spawner")
    assert planned.lock is not None and planned.refusals == ()
