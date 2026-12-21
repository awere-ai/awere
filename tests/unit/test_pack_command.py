"""The two authoring routes produce conforming packages."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from awere_sdk._authoring.cli import main as sdk_main

from awere.cli import main
from awere.package.inspection import package_digest
from awere.package.layout import MANIFEST_FILE
from examples.__main__ import awere_sdk
from tests.support.packing import derived_manifest, pack_sdk, unpacked
from tests.support.sdk_examples import SOURCE

WORLD = SOURCE / "turn_world"
SDK_PACK = ("--awere", f"{sys.executable} -m awere")
"""The `awere` command that `awere-sdk pack` and `check` run: this environment's."""


def sdk_project(directory: Path) -> Path:
    """A new SDK project `chess` (`awere-sdk init`) in `directory`; return its root."""
    awere_sdk("init", "chess", "--publisher", "bob", cwd=directory)
    return directory / "chess"


# A minimal host speaks the wire protocol directly, using only the stdlib.
HOST = """import json, socket, struct, sys
from pathlib import Path
b = json.loads(Path(sys.argv[1]).read_text())
m = json.loads((Path(b["bundle"]) / "declarations.json").read_text())
c = b["connection"]
s = socket.socket(fileno=c["fd"]) if c["kind"] == "fd" else socket.socket(socket.AF_UNIX)
if c["kind"] != "fd": s.connect(c["path"])
f = s.makefile("rb")
sequence = 0
def send(kind, body, re=None):
    global sequence
    sequence += 1
    d = {"kind": kind, "id": sequence, "instance": "" if kind == "hello" else b["instance"], "body": body}
    if re is not None: d["re"] = re
    data = bytes([0]) + json.dumps(d, sort_keys=True, separators=(",", ":")).encode()
    s.sendall(struct.pack(">I", len(data)) + data)
def receive():
    size = struct.unpack(">I", f.read(4))[0]
    return json.loads(f.read(size)[1:])
send("hello", {"instance": b["instance"], "implementation": {"name": "test", "version": "1"},
    "versions": m["protocol"]["versions"], "features": [], "limits": {"frame_limit": b["frame_limit"], "chunk_size": 65536, "evidence_window": 1},
    "declarations": {"ports": m["ports"], "category": "causal", "retry": "single_step",
        "driving": "advance", "duration_source": "model", "lookahead": 0,
        "snapshot": False, "deterministic": True}})
receive()
while True:
    call = receive()
    kind, body = call["kind"], call["body"]
    if kind == "credentials": continue
    if kind == "initialize": send("initialized", {"timers": []}, call["id"])
    elif kind == "advance":
        t = max([body["t"], *[i["effective"] for i in body.get("inputs", [])], *[i["at"] for i in body.get("timers_due", [])]])
        send("advanced", {"t_end": t, "outputs": [], "timers": {"set": [], "cancel": []}}, call["id"])
    elif kind == "close":
        send("closed", {}, call["id"])
        break
s.close()
"""


def test_sdk_init_pack_check(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    project, out = sdk_project(tmp_path), tmp_path / "out"
    assert not list(project.rglob(MANIFEST_FILE))  # a project holds no manifest
    awere_sdk(
        "pack", "--component", "chess.chess:Chess", "-o", out, *SDK_PACK, cwd=project
    )
    package = out / "components" / "chess"
    capsys.readouterr()
    schemas = str(out)
    assert main(["component", "check", str(package), "--schemas", schemas]) == 0
    assert "package digest: sha256:" in capsys.readouterr().out
    document = json.loads((package / MANIFEST_FILE).read_text())
    assert document["entry"] == "chess.chess:Chess"
    assert document["host"] == {"command": ["awere-host"]}


def test_hand_written_host_init_pack_check(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The language-neutral route: `component init` writes a development directory
    (manifest, `bundle/host`, an example data entry, a scenario); the author replaces
    the host; `component pack` packs it, and the package passes `component check`."""
    template, package = tmp_path / "host", tmp_path / "package"
    assert main(["component", "init", str(template)]) == 0
    assert sorted(path.name for path in template.iterdir()) == [
        "bundle",
        "conformance.json",
        "data",
        MANIFEST_FILE,
    ]
    document = json.loads((template / MANIFEST_FILE).read_text())
    assert document["host"] == {"command": ["host"]}
    skeleton = template / "bundle" / "host"
    assert os.access(skeleton, os.X_OK)
    bundle = template / "bundle"
    # The hand-written host reads its declarations from a file of its own bundle.
    (bundle / "declarations.json").write_text(json.dumps(document))
    (bundle / "implementation.py").write_text(HOST)
    skeleton.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "$(dirname "$0")/implementation.py" "$@"\n'
    )
    capsys.readouterr()
    assert main(["component", "pack", str(template), "-o", str(package)]) == 0
    assert "packed" in capsys.readouterr().out
    assert sorted(
        path.relative_to(package).as_posix()
        for path in package.rglob("*")
        if path.is_file()
    ) == ["bundle.tar", "conformance.json", "data/example.tar", MANIFEST_FILE]
    assert (package / MANIFEST_FILE).read_bytes() == (
        template / MANIFEST_FILE
    ).read_bytes()
    schemas = ["--schemas", str(tmp_path / "host-schemas")]
    assert main(["component", "check", str(package), *schemas, "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert "package_digest" in report
    assert "package_digest" not in report["report"]
    checks = {item["check"]: item["status"] for item in report["report"]["results"]}
    assert checks["capture_every_boundary"] == "skip"
    assert checks["snapshot_round_trip"] == "skip"
    # The host is refused once it is not executable.
    skeleton.chmod(0o644)
    arguments = ["component", "pack", str(template), "-o", str(tmp_path / "again")]
    assert main([*arguments, "--json"]) == 2
    refusal = json.loads(capsys.readouterr().out)
    assert refusal["refusals"][0]["code"] == "host_program_not_executable"
    assert not (tmp_path / "again").exists()


def test_component_pack_writes_the_compressed_form(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The refusals of pack are in `test_package_lifecycle.py`."""
    template = tmp_path / "host"
    assert main(["component", "init", str(template)]) == 0
    capsys.readouterr()
    arguments = [str(template), "-o", str(tmp_path / "gz"), "--gzip"]
    assert main(["component", "pack", *arguments, "--json"]) == 0
    written = json.loads(capsys.readouterr().out)
    assert written["format"] == "awere.cli.component-pack"
    assert written["bundle"] == "bundle.tar.gz"
    assert written["data"] == ["data/example.tar.gz"]
    assert sorted(path.name for path in (tmp_path / "gz").iterdir()) == [
        "bundle.tar.gz",
        "conformance.json",
        "data",
        MANIFEST_FILE,
    ]


def test_pack_refuses_scenario_objects_without_a_scenario_with_their_own_fix(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Not the generic "correct the development directory"."""
    template = tmp_path / "host"
    assert main(["component", "init", str(template)]) == 0
    (template / "conformance.json").unlink()
    (template / "conformance-objects").mkdir()
    (template / "conformance-objects" / "a.png").write_bytes(b"x")
    capsys.readouterr()
    assert main(["component", "pack", str(template), "-o", str(tmp_path / "out")]) == 2
    refused = capsys.readouterr().err
    assert "package_invalid" in refused
    assert "fix: write the scenario as conformance.json, or remove" in refused
    assert "correct the development directory" not in refused


@pytest.mark.parametrize("existing", ["missing", "empty", "nonempty", "file", "link"])
def test_component_init_only_accepts_empty_directories(
    tmp_path: Path, existing: str
) -> None:
    """(`awere-sdk init`'s refusals are in `packages/awere-sdk/tests/test_authoring.py`:
    `test_init_refusals`.)"""
    target = tmp_path / "target"
    if existing in {"empty", "nonempty"}:
        target.mkdir()
    if existing == "nonempty":
        (target / ".keep").write_text("keep")
    elif existing == "file":
        target.write_text("keep")
    elif existing == "link":
        other = tmp_path / "other"
        other.mkdir()
        target.symlink_to(other)
    result = main(["component", "init", str(target)])
    assert result == (0 if existing in {"missing", "empty"} else 2)
    if existing == "nonempty":
        assert os.listdir(target) == [".keep"]


def test_pack_is_deterministic_and_prints_no_digest(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    project = sdk_project(tmp_path)
    for name in ("a", "b"):
        printed = awere_sdk(
            "pack",
            "--component",
            "chess.chess:Chess",
            "-o",
            tmp_path / name,
            *SDK_PACK,
            cwd=project,
        )
        assert "digest" not in printed
    first, second = (tmp_path / name / "components" / "chess" for name in ("a", "b"))
    assert package_digest(first) == package_digest(second)


def test_sdk_console_script_is_installed() -> None:
    result = subprocess.run(
        ["awere-sdk", "--help"], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0 and "pack" in result.stdout


def test_class_declarations_changed_after_packing_never_pass_hello(
    tmp_path: Path,
) -> None:
    """The SDK host derives its manifest from the class it loads; the framework checks
    the declarations that `hello` restates against the locked manifest (the one beside
    the bundle). A class whose restated declarations changed after packing, or a
    manifest whose restated declarations were edited after packing, fails the
    handshake; declarations that `hello` does not restate (`config_schema`,
    `credentials`) are not compared, and their consistency with the code is the
    author's. A class whose declarations are invalid does not
    load."""
    from awere.base.launch.declarations import declarations_from_manifest
    from awere.base.lock.manifest import Manifest
    from awere.localrun.hosts import _difference

    package = pack_sdk(WORLD, tmp_path / "package")
    locked = Manifest.from_document(json.loads((package / MANIFEST_FILE).read_text()))
    code = unpacked(package, tmp_path / "code")
    path = code / "turn_world.py"
    original = path.read_text()
    assert 'lookahead = "1/10"' in original
    for old, new, expected in (
        ('lookahead = "1/10"', 'lookahead = "1/5"', "lookahead"),
        ("deterministic = True", "", "deterministic"),
    ):
        path.write_text(original.replace(old, new))
        claimed = Manifest.from_document(derived_manifest(code, "turn_world:World"))
        difference = _difference(
            declarations_from_manifest(locked, 10**9),
            declarations_from_manifest(claimed, 10**9),
        )
        assert difference is not None and expected in difference
    path.write_text(original.replace('lookahead = "1/10"', 'lookahead = "x"'))
    with pytest.raises(RuntimeError, match="World.lookahead"):
        derived_manifest(code, "turn_world:World")
    # A manifest edited after packing is a package of its own, whose declarations
    # the class does not restate.
    edited = json.loads((package / MANIFEST_FILE).read_text())
    edited["lookahead"] = "1"
    difference = _difference(
        declarations_from_manifest(Manifest.from_document(edited), 10**9),
        declarations_from_manifest(locked, 10**9),
    )
    assert difference is not None and "lookahead" in difference


def test_class_credential_needs_reach_the_derived_manifest(tmp_path: Path) -> None:
    code = tmp_path / "code"
    code.mkdir()
    (code / "needy.py").write_text(
        "import awere_sdk as sdk\n"
        "Config = sdk.alias('needy.config', '1.0', sdk.JsonValue)\n"
        "class Needy(sdk.Component[Config, None]):\n"
        "    api = sdk.Credential(use='insecure_plaintext', scope='https://example.test')\n"
        "    def initialize(self, ctx, config):\n"
        "        return None\n"
    )
    manifest = derived_manifest(code, "needy:Needy")
    assert manifest["credentials"] == [
        {
            "name": "api",
            "use": "insecure_plaintext",
            "scope": "https://example.test",
        }
    ]


def test_the_framework_negotiates_within_the_locked_protocol_minors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A package packed by an SDK that spoke minor 0 runs under a framework and an SDK
    that speak minor 1: the SDK host derives its manifest from the class at launch, so
    the framework offers only the minors that the locked manifest declares, and the
    handshake agrees on 1.0."""
    from awere.base.generated import host_protocol_1 as wire
    from awere.base.launch.declarations import declarations_from_manifest
    from awere.base.lock.manifest import Manifest
    from awere.base.protocol.handshake import FrameworkProfile, choose_version
    from awere.localrun import hosts as pool

    package = pack_sdk(WORLD, tmp_path / "package")
    document = json.loads((package / MANIFEST_FILE).read_text())
    document["protocol"]["versions"]["1"]["minor_max"] = 0
    locked = Manifest.from_document(document)
    assert locked.protocol.versions[1] == (0, 0)
    monkeypatch.setattr(pool, "PROTOCOL_MINOR", 1)
    versions = pool._locked_versions(locked)
    assert versions == {1: (0, 0)}
    hello = wire.HelloBody(
        instance="i",
        implementation=wire.Implementation(name="newer-sdk", version="9"),
        versions={"1": wire.VersionRange(minor_min=0, minor_max=1)},
        features=frozenset(),
        limits=wire.HostLimits(
            frame_limit=1 << 20, chunk_size=1 << 16, evidence_window=1
        ),
        declarations=declarations_from_manifest(locked, 10**9),
    )
    choice = choose_version(hello, FrameworkProfile("i", versions=versions))
    assert isinstance(choice, wire.VersionChoice) and (choice.major, choice.minor) == (
        1,
        0,
    )


def test_component_check_refuses_a_package_link(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    package = pack_sdk(WORLD, tmp_path / "package")
    (package / "linked").symlink_to(package / MANIFEST_FILE)
    capsys.readouterr()
    assert main(["component", "check", str(package), "--json"]) == 2
    captured = capsys.readouterr()
    assert "Traceback" not in captured.err + captured.out
    assert json.loads(captured.out)["format"] == "awere.cli.refusal"


@pytest.mark.parametrize("args", [[], ["init"], ["bindings"]])
def test_sdk_usage_exits_64(
    args: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as raised:
        sdk_main(args)
    assert raised.value.code == 64
    assert "usage:" in capsys.readouterr().err


def test_sdk_refusal_and_internal_error_exit_codes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from awere_sdk._authoring import template

    monkeypatch.chdir(tmp_path)  # no project here
    assert sdk_main(["pack", "--component", "a:B", "-o", str(tmp_path / "out")]) == 2

    def broken(*arguments: object) -> None:
        raise OSError("internal canary")

    monkeypatch.setattr(template, "init", broken)
    assert sdk_main(["init", str(tmp_path / "source")]) == 70


def test_experiment_init_accepts_user_files_and_refuses_an_existing_descriptor(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_path / "existing"
    path.mkdir()
    (path / "ordinary.txt").write_text("content")
    (path / "experiment.json").write_text("{}")
    assert main(["init", str(path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["format"] == "awere.cli.init"
    assert (path / "ordinary.txt").read_text() == "content"
    assert (path / "experiment.json").read_text() == "{}"
    assert main(["init", str(path), "--json"]) == 2
    assert (
        json.loads(capsys.readouterr().out)["refusals"][0]["code"]
        == "experiment_exists"
    )
