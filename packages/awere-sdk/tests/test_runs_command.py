"""The run layer's mapping of exit status, documents and notices, against a stand-in
for the `awere` command (the real one is `test_runs_real.py`)."""

from __future__ import annotations

import json
import os
import pickle
import stat
import subprocess
import sys
import time
import warnings
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

import awere_sdk as sdk
from awere_sdk import runs
from awere_sdk._authoring import framework
from awere_sdk._errors import DeclarationError, SchemaPythonError
from awere_sdk._refusal import Refusal, RefusalClass, Refused
from awere_sdk._runs import cli_1
from awere_sdk._runs.cli_1 import Notice
from awere_sdk._version import __version__

FORMAT = {"format": "awere.cli.run", "version": 1}
LOCK = "sha256:" + "0" * 64

STAND_IN = """#!{python}
import json, os, sys, time

here = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(here, "calls.log"), "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
if sys.argv[1:] == ["--version"]:
    print("awere " + open(os.path.join(here, "version")).read())
    sys.exit(0)
if sys.argv[1:3] == ["read", "trajectory"]:
    # Validate options against the real parser before returning a planned reply.
    from awere.cli.entry import build_parser
    build_parser().parse_args(sys.argv[1:])
plan = json.load(open(os.path.join(here, "plan.json")))
with open(os.path.join(here, "seen.json"), "w") as seen:
    json.dump(
        {{
            "argv": sys.argv[1:],
            "env": {{k: v for k, v in os.environ.items() if k.startswith("AWERE_")}},
            "pid": os.getpid(),
        }},
        seen,
    )
if plan.get("destination"):
    fd = int(os.environ["_AWERE_LAUNCH_NOTICE_FD"])
    for notice in plan["destination"]:
        print(notice, file=sys.stderr, flush=True)
        if os.read(fd, 1) != b"+":
            sys.exit(64)
    open(os.path.join(here, "launched"), "w").close()
if plan.get("console"):
    # Echo each console line as an event; the end of input ends the attempt.
    event = lambda **kw: print(json.dumps({{"format": "awere.cli.event", "version": 1, **kw}}), flush=True)
    event(kind="started", run_id="r", path="p", lock_digest="{lock}", notices=[])
    for line in sys.stdin:
        event(kind="command_applied", command=line.strip(), ok=True)
        if line.strip().startswith("stop"):
            break
    print(json.dumps(plan["ended"]), flush=True)
    sys.exit(plan.get("status", 0))
sys.stderr.write(plan.get("stderr", ""))
sys.stderr.flush()
if plan.get("flood"):
    sys.stderr.write("x" * plan["flood"])
    sys.stderr.flush()
for line in plan.get("stdout", []):
    print(line, flush=True)
    time.sleep(plan.get("pause", 0))
if plan.get("hang"):
    time.sleep(60)
sys.exit(plan.get("status", 0))
"""


@pytest.fixture(autouse=True)
def fresh_lockstep() -> Iterator[None]:
    """Each test checks the stand-in's version afresh."""
    framework._CHECKED.clear()
    yield
    framework._CHECKED.clear()


class Awere:
    """A stand-in `awere` in a directory: what it prints is `plan.json`."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.script = directory / "awere"
        self.script.write_text(STAND_IN.format(python=sys.executable, lock=LOCK))
        self.script.chmod(self.script.stat().st_mode | stat.S_IXUSR)
        (directory / "version").write_text(__version__)
        self.plan()

    def plan(self, **plan: object) -> None:
        (self.directory / "plan.json").write_text(json.dumps(plan))

    @property
    def command(self) -> list[str]:
        return [str(self.script)]

    @property
    def seen(self) -> dict:
        return json.loads((self.directory / "seen.json").read_text())

    @property
    def calls(self) -> list[list[str]]:
        text = (self.directory / "calls.log").read_text()
        return [json.loads(line) for line in text.splitlines()]


@pytest.fixture
def awere(tmp_path: Path) -> Awere:
    directory = tmp_path / "standin"
    directory.mkdir()
    return Awere(directory)


@pytest.fixture
def exp(awere: Awere, tmp_path: Path) -> runs.Experiment:
    return runs.Experiment(tmp_path / "study", awere=awere.command)


def document(**members: object) -> str:
    return json.dumps(members)


def result(state: str = "succeeded", **members: object) -> str:
    return document(
        **FORMAT,
        run_id="r1",
        state=state,
        lock_digest=LOCK,
        failures={},
        logs={},
        counts={"batches": 1, "outputs": 2, "evidence": 3},
        notices=[],
        **members,
    )


def refusal(**item: object) -> str:
    return document(
        format="awere.cli.refusal",
        version=1,
        refusals=[
            {
                "code": "run_unknown",
                "class": "engineering",
                "stopped": "reading it",
                "why": "no such run",
                "fix": "list the runs",
                **item,
            }
        ],
    )


def test_a_result_is_a_typed_document_and_the_arguments_are_the_commands(
    exp: runs.Experiment, awere: Awere, tmp_path: Path
) -> None:
    awere.plan(stdout=[result()])
    got = exp.run(tmp_path / "spec.json", seed=7, name="first")
    assert isinstance(got, runs.RunResult) and got.state == "succeeded"
    assert got.counts == cli_1.RunCounts(batches=1, outputs=2, evidence=3)
    assert awere.seen["argv"] == [
        "run",
        str(tmp_path / "spec.json"),
        "--experiment",
        str(tmp_path / "study"),
        "--name",
        "first",
        "--seed",
        "7",
        "--json",
    ]


def test_the_level_options_of_the_cli_are_arguments_of_a_run(
    exp: runs.Experiment, awere: Awere, tmp_path: Path
) -> None:
    awere.plan(stdout=[result()])
    exp.run(
        tmp_path / "spec.json",
        views="off",
        backend="bwrap",
        allow_environment_mismatch=True,
    )
    argv = awere.seen["argv"]
    assert argv[argv.index("--views") + 1] == "off"
    assert argv[argv.index("--backend") + 1] == "bwrap"
    assert "--allow-environment-mismatch" in argv
    exp.allow_environment_mismatch = True
    awere.plan(stdout=[result()])
    exp.rerun("run-1")
    assert "--allow-environment-mismatch" in awere.seen["argv"]


@pytest.mark.parametrize("state", ["failed", "stopped"])
def test_a_run_that_did_not_succeed_is_a_result_not_an_exception(
    exp: runs.Experiment, awere: Awere, state: str
) -> None:
    awere.plan(stdout=[result(state, end=None)], status=1)
    got = exp.rerun("r0")
    assert got.state == state


def test_a_refusal_is_raised_with_its_items_and_the_exit_status(
    exp: runs.Experiment, awere: Awere
) -> None:
    awere.plan(stdout=[refusal(pointer="/a/b")], status=2, stderr="note\n")
    with pytest.raises(runs.Refused) as caught:
        exp.read_summary("nope")
    error = caught.value
    assert isinstance(error, runs.AwereError)
    (item,) = error.refusals
    assert isinstance(item, runs.Refusal)
    assert (item.code, item.stopped, item.why, item.fix, item.pointer) == (
        "run_unknown",
        "reading it",
        "no such run",
        "list the runs",
        "/a/b",
    )
    assert item.refusal_class is runs.RefusalClass.ENGINEERING
    assert error.exit_status == 2 and error.stderr.strip() == "note"
    assert error.command[-3:] == ("--experiment", error.command[-2], "--json")


@pytest.mark.parametrize("status", [64, 70, 130])
def test_a_usage_internal_or_interrupted_exit_is_an_awere_error(
    exp: runs.Experiment, awere: Awere, status: int
) -> None:
    awere.plan(stderr="boom " * 1000, status=status)
    with pytest.raises(runs.AwereError) as caught:
        exp.list_runs()
    error = caught.value
    assert not isinstance(error, runs.Refused)
    assert error.exit_status == status
    assert len(error.stderr) == 2_000 and error.stderr.endswith("boom ")
    assert error.command[:1] == (str(awere.script),)


def test_no_document_is_an_awere_error(exp: runs.Experiment, awere: Awere) -> None:
    awere.plan(stdout=[], status=0)
    with pytest.raises(runs.AwereError, match="without a document") as caught:
        exp.list_runs()
    assert caught.value.exit_status == 0


@pytest.mark.parametrize(
    "line",
    [
        document(format="awere.cli.run", version=0),
        document(format="awere.cli.run", version=2),
        document(format="awere.cli.run", version=True),
        document(format="awere.cli.mystery", version=1),
        document(format="awere.cli.component-pack", version=1),
        "not json at all",
    ],
)
def test_a_document_of_another_format_or_version_is_not_read(
    exp: runs.Experiment, awere: Awere, line: str
) -> None:
    awere.plan(stdout=[line])
    with pytest.raises(runs.AwereError) as caught:
        exp.rerun("r0")
    assert caught.value.code in {
        "awere_document_unsupported",
        "awere_document_missing",
        "version_unsupported",
    }


def test_a_document_of_another_command_is_not_taken_for_the_one_asked_for(
    exp: runs.Experiment, awere: Awere
) -> None:
    awere.plan(stdout=[result()])
    with pytest.raises(runs.AwereError) as caught:
        exp.list_runs()
    assert caught.value.code == "awere_document_unexpected"


def test_a_document_that_does_not_fit_its_class_names_the_lockstep_fix(
    exp: runs.Experiment, awere: Awere
) -> None:
    awere.plan(stdout=[document(**FORMAT, run_id="r1")])
    with pytest.raises(runs.AwereError, match=f"awere {__version__}") as caught:
        exp.rerun("r0")
    assert caught.value.code == "awere_document_unsupported"


def test_init_decodes_a_repair(awere: Awere, tmp_path: Path) -> None:
    project = tmp_path / "repaired"
    awere.plan(
        stdout=[
            document(
                format="awere.cli.init", version=1, kind="repaired", path=str(project)
            )
        ]
    )
    experiment = runs.Experiment.init(project, awere=awere.command)
    assert isinstance(experiment.initialized, runs.InitializedRepaired)
    assert experiment.initialized.path == str(project)


def test_the_documents_are_exactly_these_versions() -> None:
    assert runs.DOCUMENTS == {
        **{
            f"awere.cli.{name}": 1
            for name in (
                "list schemas checkpoints "
                "record object lineage refusal notice views progress ended trajectory-digest specs input"
            ).split()
        },
        "awere.cli.schema-document": 1,
        "awere.cli.init": 1,
        "awere.cli.plan": 1,
        "awere.cli.install": 1,
        "awere.cli.checkpoint": 1,
        "awere.cli.gc": 1,
        "awere.cli.remove": 1,
        "awere.cli.evidence": 1,
        "awere.cli.trajectory": 1,
        "awere.cli.import": 1,
        "awere.cli.summary": 1,
        "awere.cli.export": 1,
        "awere.cli.run": 1,
        "awere.cli.event": 1,
    }


def test_credentials_and_keys_travel_in_the_environment_never_in_the_argument_vector(
    exp: runs.Experiment, awere: Awere, tmp_path: Path
) -> None:
    awere.plan(stdout=[result()])
    exp.run(
        tmp_path / "spec.json",
        credentials={"model-provider": "s3cr3t-value", "other": "v2"},
    )
    seen = awere.seen
    assert seen["env"]["AWERE_SDK_CREDENTIAL_0"] == "s3cr3t-value"
    assert seen["env"]["AWERE_SDK_CREDENTIAL_1"] == "v2"
    assert seen["argv"].count("--credential") == 2
    assert "model-provider=AWERE_SDK_CREDENTIAL_0" in seen["argv"]
    assert "other=AWERE_SDK_CREDENTIAL_1" in seen["argv"]
    assert "s3cr3t-value" not in " ".join(seen["argv"])
    awere.plan(stdout=[result()])
    exp.rerun("r0", key="ab" * 32)
    seen = awere.seen
    assert seen["env"]["AWERE_SDK_KEY"] == "ab" * 32
    assert seen["argv"][seen["argv"].index("--key") + 1] == "AWERE_SDK_KEY"
    assert "ab" * 32 not in " ".join(seen["argv"])


def test_credentials_and_debug_permission_are_per_call(
    exp: runs.Experiment, awere: Awere, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AWERE_CREDENTIAL_PROVIDER", "unused")
    awere.plan(stdout=[result()])
    exp.rerun(
        "r0", allow_no_sandbox=True, allow_path=[Path("/data/first"), "/data/second"]
    )
    argv = awere.seen["argv"]
    assert "--allow-no-sandbox" in argv
    assert [argv[i + 1] for i, word in enumerate(argv) if word == "--allow-path"] == [
        "/data/first",
        "/data/second",
    ]
    assert "--credential" not in awere.seen["argv"]
    exp.rerun("r0")
    assert "--allow-no-sandbox" not in awere.seen["argv"]
    assert "--allow-path" not in awere.seen["argv"]
    assert "--credential" not in awere.seen["argv"]


def test_a_key_error_does_not_carry_the_key(exp: runs.Experiment, awere: Awere) -> None:
    awere.plan(stderr="bad key", status=70)
    with pytest.raises(runs.AwereError) as caught:
        exp.export_run("r0", "out.awere-run", key="cd" * 32)
    assert "cd" * 32 not in " ".join(caught.value.command)
    assert "--key" in caught.value.command


def test_a_spec_mapping_uses_a_temporary_directory_and_leaves_base_empty(
    exp: runs.Experiment, awere: Awere, tmp_path: Path
) -> None:
    base = tmp_path / "base"
    base.mkdir()
    spec = {"format": "awere.run-spec", "components": {"a": {"path": "build/a"}}}
    awere.plan(stdout=[result()])
    exp.run(spec, base=base)
    written = Path(awere.seen["argv"][1])
    assert written.parent != base and not written.parent.exists()
    assert not written.exists() and list(base.iterdir()) == []
    # Without `base` it goes to a temporary directory, which is removed too.
    exp.run(spec)
    written = Path(awere.seen["argv"][1])
    assert written.parent != base and not written.parent.exists()
    # A path is used as it is, and kept.
    kept = tmp_path / "spec.json"
    kept.write_text("{}")
    exp.run(kept)
    assert awere.seen["argv"][1] == str(kept) and kept.exists()


def test_the_spec_file_holds_the_mapping_the_command_reads(
    exp: runs.Experiment, awere: Awere, tmp_path: Path
) -> None:
    seen: dict = {}

    def capture(argv: list[str]) -> None:
        seen.update(json.loads(Path(argv[1]).read_text()))

    awere.plan(stdout=[result()])
    spec = {"format": "awere.run-spec", "n": [1, 2]}
    from awere_sdk._runs import _experiment

    with _experiment._json_file(spec, tmp_path) as path:
        capture(["run", path])
    assert seen == spec


@pytest.mark.parametrize("as_changes", [False, True])
def test_document_paths_are_rebased_without_changing_other_members(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, as_changes: bool
) -> None:
    from awere_sdk._runs import _experiment

    base = tmp_path / "project"
    base.mkdir()
    monkeypatch.chdir(tmp_path)
    absolute = str(tmp_path / "absolute")
    digest = "sha256:" + "a" * 64
    components = {
        "relative": {"path": "build/a"},
        "absolute": {"path": absolute},
        "installed": {"digest": digest},
    }
    spec = {
        "format": "awere.run-spec",
        "components": components,
        "instances": {"a": {"config": {"path": "keep/this", "component": "keep"}}},
        "network": {"routes": {"a.test": {"paths": ["/keep"]}}},
    }
    changes = [
        {"kind": "rebind", "instance": "a", "component": "build/a"},
        {"kind": "rebind", "instance": "b", "component": absolute},
        {"kind": "rebind", "instance": "c", "component": digest},
        {"kind": "rebind", "instance": "d", "component": {"package_digest": digest}},
        {"kind": "set_config", "instance": "a", "config": {"path": "keep/this"}},
    ]
    original = (
        {"format": "awere.change-set", "version": 1, "changes": changes}
        if as_changes
        else spec
    )
    before = json.dumps(original, sort_keys=True)
    base.chmod(0o555)
    try:
        with _experiment._json_file(original, "project") as name:
            written = Path(name)
            assert written.parent != base and written.is_file()
            document = json.loads(written.read_text())
            expected = json.loads(before)
            if as_changes:
                expected["changes"][0]["component"] = str(base / "build/a")
            else:
                expected["components"]["relative"]["path"] = str(base / "build/a")
            assert document == expected
            assert list(base.iterdir()) == []
        assert not written.parent.exists()
    finally:
        base.chmod(0o755)
    assert json.dumps(original, sort_keys=True) == before


def test_changes_may_be_a_list(
    exp: runs.Experiment, awere: Awere, tmp_path: Path
) -> None:
    awere.plan(stdout=[result()])
    exp.restore("r0", "cp-1-1", changes=[{"op": "x"}], base=tmp_path)
    argv = awere.seen["argv"]
    assert argv[:3] == ["restore", "r0", "cp-1-1"]
    assert "--changes" in argv
    assert not Path(argv[argv.index("--changes") + 1]).exists()


def test_a_result_names_its_run(exp: runs.Experiment, awere: Awere) -> None:
    awere.plan(stdout=[result()])
    first = exp.rerun("r0")
    awere.plan(stdout=[result()])
    exp.derive(first, "cp-1-1")
    assert awere.seen["argv"][:3] == ["derive", "r1", "cp-1-1"]
    awere.plan(stdout=[result()])
    exp.derive(first)
    assert awere.seen["argv"][:2] == ["derive", "r1"]


def test_notices_on_standard_error_are_warnings(
    exp: runs.Experiment, awere: Awere
) -> None:
    notice = document(
        format="awere.cli.notice",
        version=1,
        notices=[
            {
                "code": "run_name_shadows_id_prefix",
                "message": "m",
                "subjects": ["a", "b"],
            }
        ],
    )
    awere.plan(stdout=[result()], stderr=notice + "\nplain text\n")
    with pytest.warns(runs.AwereNotice) as caught:
        exp.rerun("r0")
    (warning,) = caught
    assert warning.filename == __file__
    notice_ = warning.message
    assert isinstance(notice_, runs.AwereNotice)
    assert notice_.code == "run_name_shadows_id_prefix"
    assert notice_.subjects == ("a", "b")
    # Tests can turn them into errors.
    with warnings.catch_warnings():
        warnings.simplefilter("error", runs.AwereNotice)
        with pytest.raises(runs.AwereNotice):
            exp.rerun("r0")


def test_a_notice_is_not_part_of_the_error_text(
    exp: runs.Experiment, awere: Awere
) -> None:
    notice = document(
        format="awere.cli.notice",
        version=1,
        notices=[{"code": "weaker_setting_applied", "message": "m", "subjects": []}],
    )
    awere.plan(stdout=[refusal()], status=2, stderr=notice + "\nreal problem\n")
    with pytest.warns(runs.AwereNotice), pytest.raises(runs.Refused) as caught:
        exp.export_run("r0", "x")
    assert caught.value.stderr.strip() == "real problem"


# Finding awere and lockstep ----------------------------------------------------------


def test_the_version_is_checked_once_per_process_and_command(
    exp: runs.Experiment, awere: Awere
) -> None:
    awere.plan(stdout=[result()])
    for _ in range(3):
        exp.rerun("r0")
    other = runs.Experiment(exp.path, awere=awere.command)
    other.rerun("r0")
    assert [c for c in awere.calls if c == ["--version"]] == [["--version"]]


def test_another_version_is_refused(exp: runs.Experiment, awere: Awere) -> None:
    (awere.directory / "version").write_text("1.0.0")
    with pytest.raises(runs.Refused) as caught:
        exp.list_runs()
    assert caught.value.refusals[0].code == "awere_version_unsupported"
    assert __version__ in caught.value.refusals[0].why


def test_a_missing_awere_is_refused(tmp_path: Path) -> None:
    exp = runs.Experiment(tmp_path, awere=[str(tmp_path / "no-such-awere")])
    with pytest.raises(runs.Refused) as caught:
        exp.list_runs()
    assert caught.value.refusals[0].code == "awere_not_found"


def test_awere_is_found_beside_the_interpreter_before_path(
    awere: Awere, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rule of the authoring tools and the run layer: the named command, else the
    `awere` beside `sys.executable`, else `PATH`."""
    bin_dir = tmp_path / "env" / "bin"
    bin_dir.mkdir(parents=True)
    interpreter = bin_dir / "python"
    interpreter.symlink_to(sys.executable)
    beside = Awere(bin_dir)  # writes bin/awere
    on_path = tmp_path / "path"
    on_path.mkdir()
    elsewhere = Awere(on_path)
    monkeypatch.setattr(sys, "executable", str(interpreter))
    monkeypatch.setenv("PATH", str(on_path))
    assert runs.Experiment(tmp_path).awere == (str(beside.script),)
    framework._CHECKED.clear()
    # The named command wins.
    named = runs.Experiment(tmp_path, awere=elsewhere.command)
    assert named.awere == (str(elsewhere.script),)
    # Without an `awere` beside the interpreter, PATH.
    beside.script.unlink()
    framework._CHECKED.clear()
    assert runs.Experiment(tmp_path).awere == (str(elsewhere.script),)
    # The authoring tools use the same rule.
    assert framework.find_awere(None, "testing").command == (str(elsewhere.script),)


def test_the_interpreter_is_not_resolved_through_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A virtual environment's `python` is a link to the base interpreter: `awere`
    is looked for beside the link, where the environment installed it."""
    real = tmp_path / "base"
    real.mkdir()
    link_dir = tmp_path / "venv" / "bin"
    link_dir.mkdir(parents=True)
    (link_dir / "python").symlink_to(sys.executable)
    environment = Awere(link_dir)
    monkeypatch.setattr(sys, "executable", str(link_dir / "python"))
    monkeypatch.setenv("PATH", str(real))
    assert framework.beside_python() == str(environment.script)


# Streams -----------------------------------------------------------------------------


def trajectory_digest(**members: object) -> str:
    return document(
        **{
            "format": "awere.cli.trajectory-digest",
            "version": 1,
            "run_id": "r1",
            "lineage": False,
            "ended": True,
            "digest": LOCK,
            **members,
        }
    )


@pytest.mark.parametrize("option", ["--json", "--unknown-option"])
def test_trajectory_double_uses_the_real_digest_options(
    awere: Awere, option: str
) -> None:
    awere.plan(stdout=[trajectory_digest()])
    completed = subprocess.run(
        [*awere.command, "read", "trajectory", "r1", "--digest", option],
        capture_output=True,
        text=True,
        check=False,
    )
    if option == "--json":
        assert completed.returncode == 0
        assert json.loads(completed.stdout) == json.loads(trajectory_digest())
        return
    assert completed.returncode == 64
    assert completed.stdout == ""
    assert f"unrecognized arguments: {option}" in completed.stderr


@pytest.mark.parametrize("selector", ["r1", "r", "first", "result"])
@pytest.mark.parametrize("lineage", [False, True])
def test_trajectory_digest_reads_one_document_for_a_selector_or_result(
    exp: runs.Experiment, awere: Awere, selector: str, lineage: bool
) -> None:
    run = runs.RunResult.decode(result().encode()) if selector == "result" else selector
    awere.plan(stdout=[trajectory_digest(lineage=lineage)])
    got = exp.read_trajectory_digest(run, lineage=lineage)
    assert type(got) is runs.TrajectoryDigest is cli_1.TrajectoryDigest
    assert (
        got.format,
        got.version,
        got.run_id,
        got.lineage,
        got.ended,
        got.digest,
    ) == ("awere.cli.trajectory-digest", 1, "r1", lineage, True, LOCK)
    assert awere.seen["argv"] == [
        "read",
        "trajectory",
        "r1" if selector == "result" else selector,
        "--experiment",
        str(exp.path),
        "--digest",
        *(["--lineage"] if lineage else []),
        "--jsonl",
    ]


@pytest.mark.parametrize("path_reader", [False, True])
@pytest.mark.parametrize("ended", [False, True])
def test_trajectory_digest_passes_keys_and_root_pins_and_preserves_end_status(
    exp: runs.Experiment, awere: Awere, path_reader: bool, ended: bool
) -> None:
    key = "a" * 64
    awere.plan(stdout=[trajectory_digest(ended=ended)])
    if path_reader:
        path = runs.RunPath("run.awere-run", awere=awere.command)
        got = path.read_trajectory_digest(key=key, expect_root=LOCK)
        target = ["--path", "run.awere-run"]
    else:
        got = exp.read_trajectory_digest("r1", key=key, expect_root=LOCK)
        target = ["r1", "--experiment", str(exp.path)]
    assert got.ended is ended and got.digest == LOCK
    assert awere.seen["argv"] == [
        "read",
        "trajectory",
        *target,
        "--digest",
        "--key",
        "AWERE_SDK_KEY",
        "--expect-root",
        LOCK,
        "--jsonl",
    ]
    assert awere.seen["env"]["AWERE_SDK_KEY"] == key
    assert key not in repr(awere.seen["argv"])


@pytest.mark.parametrize("path_reader", [False, True])
@pytest.mark.parametrize("code", ["source_not_found", "history_unavailable"])
def test_trajectory_digest_preserves_command_refusals(
    exp: runs.Experiment, awere: Awere, path_reader: bool, code: str
) -> None:
    awere.plan(stdout=[refusal(code=code)], status=2, stderr="details")
    with pytest.raises(runs.Refused) as caught:
        if path_reader:
            runs.RunPath("run.awere-ckpt", awere=awere.command).read_trajectory_digest()
        else:
            exp.read_trajectory_digest("r1", lineage=True)
    assert caught.value.refusals[0].code == code
    assert caught.value.exit_status == 2 and caught.value.stderr == "details"


@pytest.mark.parametrize("path_reader", [False, True])
@pytest.mark.parametrize(
    ("line", "code"),
    [
        ("not json", "awere_document_missing"),
        (trajectory_digest(version=2), "version_unsupported"),
        (trajectory_digest(ended="false"), "awere_document_unsupported"),
        (trajectory_digest(digest="bad"), "awere_document_unsupported"),
        (
            document(format="awere.cli.trajectory-digest", version=1),
            "awere_document_unsupported",
        ),
        (result(), "awere_document_unexpected"),
    ],
)
def test_trajectory_digest_rejects_malformed_or_unexpected_documents(
    exp: runs.Experiment, awere: Awere, path_reader: bool, line: str, code: str
) -> None:
    awere.plan(stdout=[line])
    with pytest.raises(runs.AwereError) as caught:
        if path_reader:
            runs.RunPath("run", awere=awere.command).read_trajectory_digest()
        else:
            exp.read_trajectory_digest("r1")
    assert caught.value.code == code


def trajectory_line(part: str = "outputs") -> str:
    return document(
        format="awere.cli.trajectory", version=1, part=part, record={"n": 1}
    )


def test_a_stream_is_read_lazily_and_stops_the_command_when_closed(
    exp: runs.Experiment, awere: Awere
) -> None:
    awere.plan(stdout=[trajectory_line() for _ in range(3)], pause=0.05, hang=True)
    lines = exp.read_trajectory("r0")
    first = next(lines)
    assert isinstance(first, runs.TrajectoryLine) and first.part == "outputs"
    pid = awere.seen["pid"]
    os.kill(pid, 0)  # still running: the iterator read one line only
    lines.close()  # type: ignore[attr-defined]
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
        try:
            os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            pass
    else:
        pytest.fail("closing the iterator left the command running")


def test_a_stream_reads_to_the_end_and_checks_the_exit_status(
    exp: runs.Experiment, awere: Awere
) -> None:
    awere.plan(stdout=[trajectory_line(), trajectory_line("cuts")])
    assert [line.part for line in exp.read_trajectory("r0")] == ["outputs", "cuts"]
    assert awere.seen["argv"][-1] == "--jsonl"
    awere.plan(stdout=[trajectory_line()], status=70, stderr="trouble")
    with pytest.raises(runs.AwereError, match="exited 70") as caught:
        list(exp.read_trajectory("r0"))
    assert caught.value.stderr == "trouble"


def test_a_stream_that_refuses_raises_when_read(
    exp: runs.Experiment, awere: Awere
) -> None:
    awere.plan(stdout=[refusal()], status=2)
    lines = exp.read_records("nope")  # nothing runs before the first read
    with pytest.raises(runs.Refused):
        next(lines)


def test_a_flood_on_standard_error_does_not_block_a_stream(
    exp: runs.Experiment, awere: Awere
) -> None:
    awere.plan(stdout=[trajectory_line() for _ in range(5)], flood=2_000_000)
    assert len(list(exp.read_trajectory("r0"))) == 5


def test_object_bytes_reads_through_a_temporary_file(
    exp: runs.Experiment, awere: Awere, tmp_path: Path
) -> None:
    out_document = document(
        format="awere.cli.object", version=1, digest=LOCK, size=3, out="x"
    )
    script = awere.script.read_text().replace(
        "sys.stderr.write(plan.get",
        "out = sys.argv[sys.argv.index('--out') + 1]\n"
        "open(out, 'wb').write(b'abc') if '--out' in sys.argv else None\n"
        "sys.stderr.write(plan.get",
        1,
    )
    awere.script.write_text(script)
    awere.plan(stdout=[out_document])
    assert exp.object_bytes("r0", LOCK) == b"abc"
    target = Path(awere.seen["argv"][awere.seen["argv"].index("--out") + 1])
    assert not target.exists() and not target.parent.exists()


# A live attempt -----------------------------------------------------------------------


def ended(state: str = "succeeded") -> dict:
    return {
        "format": "awere.cli.event",
        "version": 1,
        "kind": "ended",
        "run_id": "r1",
        "state": state,
        "lock_digest": LOCK,
        "failures": {},
        "logs": {},
        "counts": {"batches": 0, "outputs": 0, "evidence": 0},
        "notices": [],
    }


def test_a_live_attempt_sends_console_commands_and_ends_with_its_result(
    exp: runs.Experiment, awere: Awere, tmp_path: Path
) -> None:
    awere.plan(console=True, ended=ended())
    with exp.start_run(tmp_path / "spec.json", seed=1) as attempt:
        events = attempt.events()
        started = next(events)
        assert isinstance(started, runs.EventStarted)
        attempt.pause()
        attempt.resume()
        attempt.checkpoint()
        attempt.stop(now=True)
        rest = list(events)
        result = attempt.wait()
    assert [e.command for e in rest if isinstance(e, runs.EventCommandApplied)] == [
        "pause",
        "resume",
        "checkpoint",
        "stop --now",
    ]
    assert isinstance(rest[-1], runs.EventEnded)
    assert isinstance(result, runs.RunResult)
    assert (result.format, result.version) == ("awere.cli.run", 1)
    assert result.run_id == "r1" and result.state == "succeeded"
    assert awere.seen["argv"][-1] == "--jsonl"


def test_closing_the_console_ends_the_input(
    exp: runs.Experiment, awere: Awere, tmp_path: Path
) -> None:
    awere.plan(console=True, ended=ended("stopped"), status=1)
    with exp.start_run(tmp_path / "spec.json") as attempt:
        attempt.close_console()
        assert attempt.wait().state == "stopped"


def test_leaving_a_live_attempt_early_stops_it(
    exp: runs.Experiment, awere: Awere, tmp_path: Path
) -> None:
    awere.plan(console=True, ended=ended("stopped"), status=1)
    with pytest.raises(KeyError):
        with exp.start_run(tmp_path / "spec.json") as attempt:
            next(attempt.events())
            raise KeyError("the test failed")
    # The stand-in leaves on `stop`, so the attempt is over.
    deadline = time.monotonic() + 10
    pid = awere.seen["pid"]
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    pytest.fail("the attempt outlived its context")


def test_a_live_attempt_that_is_refused_raises_when_read(
    exp: runs.Experiment, awere: Awere, tmp_path: Path
) -> None:
    awere.plan(stdout=[refusal(code="spec_invalid")], status=2)
    with exp.start_run(tmp_path / "spec.json") as attempt:
        with pytest.raises(runs.Refused) as caught:
            attempt.wait()
    assert caught.value.refusals[0].code == "spec_invalid"


def test_a_stream_without_an_ended_event_is_an_error(
    exp: runs.Experiment, awere: Awere, tmp_path: Path
) -> None:
    awere.plan(stdout=[], status=70, stderr="crashed")
    with exp.start_run(tmp_path / "spec.json") as attempt:
        with pytest.raises(runs.AwereError, match="exited 70") as caught:
            attempt.wait()
    assert caught.value.exit_status == 70


# The generated documents --------------------------------------------------------------


def test_every_document_class_of_the_schema_is_exported() -> None:
    schema = json.loads(
        (
            Path(__file__).parents[3] / "spec/schema/awere/schemas/cli-1.0.json"
        ).read_text()
    )
    exported = set(runs.__all__)
    # The SDK command wrapper does not expose these responses.
    later = {
        "NetworkLine",
        "ExperimentFormat",
        "ConvertedRun",
        "ExternalPath",
        "ExperimentConverted",
        "ComponentListing",
        "ComponentListingEntry",
        "PoolListing",
        "PoolListingEntry",
        "Removed",
        "RemovalEntry",
        # `awere release …` is an author's command; `awere-sdk pack` writes releases itself.
        "ReleaseCheck",
        "ReleaseConvert",
        "ReleasePack",
    }
    for name in set(schema["types"]) - later:
        expected = "RefusalDocument" if name == "Refusal" else name
        assert expected in exported or any(e.startswith(name) for e in exported), name
    for name in (
        "RunResult",
        "Event",
        "Plan",
        "Summary",
        "Checkpoints",
        "CheckpointView",
        "TrajectoryLine",
        "TrajectoryDigest",
        "RecordLine",
        "EvidenceLine",
        "Lineage",
        "Listing",
        "Schemas",
        "Installed",
        "Imported",
        "Exported",
        "Garbage",
        "ObjectWritten",
        "Initialized",
        "Failure",
        "RefusalItem",
        "Notice",
    ):
        assert name in exported, name


def test_the_nested_document_classes_have_names_not_generated_ones() -> None:
    named = {
        "CheckpointComponent",
        "CheckpointEntry",
        "ComponentCheck",
        "GarbageRun",
        "LineageLevel",
        "ListingOrigin",
        "ListingRun",
        "PlanInstance",
        "PlanNetworkName",
        "PlanNetworkNeed",
        "ProtocolCase",
        "RenamedDirectory",
        "SchemaCheckDocument",
        "SchemaCheckProblem",
        "UnrestorableStream",
    }
    assert named <= set(runs.__all__)
    # No class is named for its position in a document (`ListingRunsItem`): the names
    # that end in `Item` are the type `RefusalItem` and none else.
    positional = [
        name
        for name in dir(cli_1)
        if name.endswith("Item") and name != "RefusalItem" and name[0].isupper()
    ]
    assert positional == []
    assert runs.ListingRun.__name__ == "ListingRun"


def test_the_generated_module_records_the_digest_of_its_schema() -> None:
    from awere_sdk._lang.document import schema_digest
    from awere_sdk.canonical import parse_json_bytes

    path = Path(__file__).parents[3] / "spec/schema/awere/schemas/cli-1.0.json"
    assert cli_1.SCHEMA_DIGEST == schema_digest(parse_json_bytes(path.read_bytes()))
    assert (
        f"({cli_1.SCHEMA_DIGEST})"
        in (Path(cli_1.__file__).read_text().split("\n", 3)[2])
    )


def test_the_run_layer_has_one_refusal_type() -> None:
    from awere_sdk import _refusal

    assert runs.Refusal is _refusal.Refusal
    assert issubclass(runs.Refused, _refusal.Refused)
    assert runs.Refused is not _refusal.Refused


def test_a_failure_document_decodes_with_its_optional_members() -> None:
    body = {
        "class": "component_error",
        "finder": "host",
        "message": "boom",
        "call": {"kind": "advance"},
    }
    failure = runs.Failure.decode(json.dumps(body).encode())
    assert failure.class_ == "component_error" and failure.call is not None
    assert failure.call.execution is None and failure.code is None
    assert failure.component_diagnosis is None and failure.detail is None


def test_stand_in_helpers_are_valid_json_lines() -> None:
    for line in (result(), refusal(), trajectory_line()):
        assert json.loads(line)["format"].startswith("awere.cli.")
    _: Callable[..., object] = runs.Experiment


def test_fields_added_to_public_documents_have_compatible_defaults() -> None:
    """Constructor calls that were valid before the fields were added stay valid."""
    component = cli_1.CheckpointComponent(kind="none", entries={})
    assert component.directories == {}
    assert cli_1.CheckpointComponent.decode(component.encode()) == component
    line = cli_1.EvidenceLine(
        format="awere.cli.evidence",
        version=1,
        attempt="a",
        instance="i",
        execution="e",
        sequence=1,
        record=None,
    )
    assert line.t == 0
    assert cli_1.EvidenceLine.decode(line.encode()) == line


@pytest.mark.parametrize(
    ("method", "args"),
    [
        ("run", ("spec.json",)),
        ("rerun", ("r",)),
        ("restore", ("r", "cp")),
        ("derive", ("r", "cp")),
    ],
)
def test_named_probe_acceptances_reach_each_run_command(
    exp: runs.Experiment,
    awere: Awere,
    method: str,
    args: tuple[str, ...],
) -> None:
    awere.plan(stdout=[result()])
    getattr(exp, method)(
        *args, accept_probe_failure=["filesystem/write", "process/signal"]
    )
    words = awere.seen["argv"]
    assert [
        words[i + 1] for i, word in enumerate(words) if word == "--accept-probe-failure"
    ] == [
        "filesystem/write",
        "process/signal",
    ]


def test_probe_acceptance_defaults_can_be_overridden(
    exp: runs.Experiment, awere: Awere
) -> None:
    exp.accept_probe_failure = ("filesystem/write",)
    awere.plan(stdout=[result()])
    exp.rerun("r")
    assert "--accept-probe-failure" in awere.seen["argv"]
    awere.plan(stdout=[result()])
    exp.rerun("r", accept_probe_failure=())
    assert "--accept-probe-failure" not in awere.seen["argv"]


@pytest.mark.parametrize(
    ("method", "args"),
    [
        ("start_run", ("spec.json",)),
        ("start_rerun", ("r",)),
        ("start_restore", ("r", "cp")),
        ("start_derive", ("r", "cp")),
    ],
)
def test_live_run_commands_accept_named_probe_failures(
    exp: runs.Experiment,
    awere: Awere,
    method: str,
    args: tuple[str, ...],
) -> None:
    awere.plan(console=True, ended=ended())
    with getattr(exp, method)(
        *args, accept_probe_failure=["filesystem/write"]
    ) as attempt:
        next(attempt.events())
        words = awere.seen["argv"]
        assert words[words.index("--accept-probe-failure") + 1] == "filesystem/write"
        attempt.close_console()
        attempt.wait()


def test_plan_returns_resolved_name_references(
    exp: runs.Experiment, awere: Awere
) -> None:
    reference = "1.0.0"
    awere.plan(
        stdout=[
            document(
                format="awere.cli.plan",
                version=1,
                operation="run",
                source={},
                changes=[],
                not_checked=[],
                lock={},
                lock_digest=LOCK,
                seed=23,
                instances={},
                connections=0,
                engineering={"workers": 1, "eager_advance": "never"},
                network=[],
                notices=[],
                references=[
                    {
                        "pointer": "/components/alice.echo.worker",
                        "reference": reference,
                        "resolved": "alice.echo.worker@1.0.0",
                        "digest": LOCK,
                    }
                ],
            )
        ]
    )
    plan = exp.plan(
        {
            "format": "awere.run-spec",
            "version": 1,
            "options": {"isolation": "debug"},
            "components": {"alice.echo.worker": reference},
            "instances": {},
        }
    )
    (found,) = plan.references
    assert isinstance(found, runs.PlanReference)
    assert found.reference == reference and found.resolved == "alice.echo.worker@1.0.0"


def test_named_input_commands_and_documents(
    exp: runs.Experiment, awere: Awere, tmp_path: Path
) -> None:
    key = "42" * 32
    digest = "sha256:" + "a" * 64
    original = "{}\r\n"
    source = tmp_path / "input.json"
    for group, kind, add, listing, show, remove in (
        (
            "spec",
            "run_spec",
            exp.add_spec,
            exp.list_specs,
            exp.show_spec,
            exp.remove_spec,
        ),
        (
            "change",
            "change_set",
            exp.add_change,
            exp.list_changes,
            exp.show_change,
            exp.remove_change,
        ),
    ):
        document = {
            "format": "awere.cli.specs",
            "version": 1,
            "kind": kind,
            "documents": [{"name": "study", "digest": digest, "text": original}],
        }
        for words, invoke in (
            (["add", group, "study", str(source)], lambda: add("study", source)),
            (["list", group + "s"], listing),
            (["show", group, "study"], lambda: show("study")),
        ):
            awere.plan(stdout=[json.dumps(document)])
            answer = invoke()
            assert isinstance(answer, runs.Specs)
            assert answer.documents[0].text == original
            assert awere.seen["argv"][: len(words)] == words

        removed = {
            "format": "awere.cli.remove",
            "version": 1,
            "kind": group,
            "deleted": True,
            "items": [
                {
                    "name": "study",
                    "digest": digest,
                    "files": 1,
                    "bytes": len(original),
                    "used_by": [],
                }
            ],
        }
        awere.plan(stdout=[json.dumps(removed)])
        answer = remove("study")
        assert answer.documents[0].digest == digest
        assert answer.documents[0].text is None
        assert awere.seen["argv"][:3] == ["remove", group, "study"]

    awere.plan(stdout=[json.dumps(document)])
    exp.add_change("study", from_run="origin", attempt=2, key=key)
    argv = awere.seen["argv"]
    assert argv[argv.index("--from-run") + 1] == "origin"
    assert argv[argv.index("--attempt") + 1] == "2"
    assert key not in argv

    input_document = {
        "format": "awere.cli.input",
        "version": 1,
        "kind": "change_set",
        "digest": digest,
        "source": "input.json",
        "text": original,
    }
    awere.plan(stdout=[json.dumps(input_document)])
    item = exp.read_spec("origin", attempt=2, key=key)
    assert isinstance(item, runs.Input) and item.text == original
    assert awere.seen["argv"][:3] == ["read", "spec", "origin"]
    awere.plan(stdout=[json.dumps(input_document)])
    reader = runs.RunPath(source, awere=exp.awere)
    assert reader.read_spec().digest == digest
    assert awere.seen["argv"][:4] == ["read", "spec", "--path", str(source)]
    del input_document["source"]
    awere.plan(stdout=[json.dumps(input_document)])
    item = reader.read_spec()
    assert item.source is None
    assert "source" not in json.loads(item.encode())


def test_named_selectors_and_save_pass_through_to_the_cli(
    exp: runs.Experiment, awere: Awere
) -> None:
    awere.plan(stdout=[result()])
    exp.run("named")
    assert awere.seen["argv"][:2] == ["run", "named"]
    awere.plan(stdout=[result()])
    exp.run(Path("extensionless"), save="saved")
    argv = awere.seen["argv"]
    assert argv[:2] == ["run", "./extensionless"]
    assert argv[argv.index("--save") + 1] == "saved"
    awere.plan(stdout=[result()])
    exp.derive("origin", "cp-1-1", changes="named-changes")
    argv = awere.seen["argv"]
    assert argv[argv.index("--changes") + 1] == "named-changes"
    assert "--in-memory-input" not in argv


@pytest.mark.parametrize("live", [False, True])
@pytest.mark.parametrize("explicit", [False, True])
def test_in_memory_run_uses_only_an_explicit_name(
    exp: runs.Experiment, awere: Awere, live: bool, explicit: bool
) -> None:
    spec = {"format": "awere.run-spec", "version": 1}
    name = "chosen" if explicit else None
    if live:
        awere.plan(console=True, ended=ended())
        with exp.start_run(spec, name=name) as attempt:
            attempt.close_console()
            attempt.wait()
    else:
        awere.plan(stdout=[result()])
        exp.run(spec, name=name)
    argv = awere.seen["argv"]
    assert argv[0] == "run" and Path(argv[1]).name == "document.json"
    assert "--in-memory-input" in argv
    if explicit:
        assert argv[argv.index("--name") + 1] == "chosen"
    else:
        assert "--name" not in argv


@pytest.mark.parametrize("verb", ["restore", "derive"])
@pytest.mark.parametrize("live", [False, True])
def test_in_memory_changes_omit_the_transport_filename(
    exp: runs.Experiment, awere: Awere, verb: str, live: bool
) -> None:
    changes = [{"kind": "settings", "recording": "digest"}]
    if live:
        awere.plan(console=True, ended=ended())
        with getattr(exp, f"start_{verb}")("r0", "cp-1-1", changes=changes) as attempt:
            attempt.close_console()
            attempt.wait()
    else:
        awere.plan(stdout=[result()])
        getattr(exp, verb)("r0", "cp-1-1", changes=changes)
    argv = awere.seen["argv"]
    assert "--in-memory-input" in argv
    assert Path(argv[argv.index("--changes") + 1]).name == "document.json"


def test_experiment_export_and_init_options_pass_through(
    exp: runs.Experiment, awere: Awere, tmp_path: Path
) -> None:
    exported = json.dumps(
        {
            "format": "awere.cli.export",
            "version": 1,
            "kind": "experiment_export",
            "path": "/out.awere-exp",
            "content_root": "sha256:" + "a" * 64,
            "runs": [],
            "packages": [],
            "schemas": [],
            "sources": [],
            "attachments": [],
            "inventory": {},
            "portability": [],
        }
    )
    awere.plan(stdout=[exported])
    out = exp.export_experiment(
        tmp_path / "exp.awere-exp",
        data=True,
        complete=True,
        accept_carriers=True,
        source_key="11" * 32,
        key="22" * 32,
    )
    assert out.kind == "experiment_export"
    argv = awere.seen["argv"]
    assert "--data" in argv
    assert "--complete" in argv
    assert "--accept-carriers" in argv
    assert awere.seen["env"]["AWERE_SDK_SOURCE_KEY"] == "11" * 32
    assert awere.seen["env"]["AWERE_SDK_KEY"] == "22" * 32

    initialized = json.dumps(
        {
            "format": "awere.cli.init",
            "version": 1,
            "kind": "loaded",
            "path": str(tmp_path / "clone"),
            "content_root": "sha256:" + "a" * 64,
            "runs": [],
            "packages": [],
            "schemas": [],
            "sources": [],
            "attachments": [],
        }
    )
    awere.plan(stdout=[initialized])
    loaded = runs.Experiment.init(
        tmp_path / "clone",
        from_export=tmp_path / "exp.awere-exp",
        trusted=True,
        key="22" * 32,
        source_key="11" * 32,
        awere=awere.command,
    )
    assert loaded.initialized is not None and loaded.initialized.kind == "loaded"
    assert "--trusted" in awere.seen["argv"]
    assert awere.seen["env"]["AWERE_SDK_KEY"] == "22" * 32
    assert awere.seen["env"]["AWERE_SDK_SOURCE_KEY"] == "11" * 32


def test_errors_and_notices_survive_another_process() -> None:
    """`pytest -n` and process pools rebuild them from a pickle or their arguments."""
    refusal = Refusal("code", "stopped", "why", "fix", RefusalClass.VALIDITY)
    notice = runs.AwereNotice(Notice(code="code", message="text", subjects=("a",)))
    errors: list[Exception] = [
        runs.AwereError("text", command=["awere"], exit_status=70, code="code"),
        runs.Refused(refusal, refusal, command=["awere"], exit_status=3, stderr="x"),
        notice,
        Refused(refusal, refusal),
        sdk.AuthorError("text"),
        DeclarationError("text", "fix it"),
        sdk.SchemaError("text", "/delay"),
        SchemaPythonError("text", "schema_name_clash"),
        sdk.Refuse("text"),
        sdk.Invalid("/delay", "text"),
        sdk.NetworkError("denied", 403, 4, resolved=True),
        sdk.Fail("text", "code", {"a": 1}),
    ]
    public = {
        value
        for module in (sdk, runs)
        for name, value in vars(module).items()
        if not name.startswith("_")
        and isinstance(value, type)
        and issubclass(value, BaseException)
    }
    assert public <= {type(error) for error in errors}
    for error in errors:
        copy = pickle.loads(pickle.dumps(error))
        assert type(copy) is type(error)
        assert str(copy) == str(error)
        assert vars(copy) == vars(error)
    assert str(type(notice)(*notice.args)) == str(notice) == "code: text"


def _destination(host: str) -> str:
    return document(
        format="awere.cli.notice",
        version=1,
        notices=[
            {
                "code": "credential_destination",
                "message": f"key k → {host}",
                "subjects": [],
            }
        ],
    )


@pytest.mark.parametrize("operation", ["run", "rerun", "restore", "derive"])
@pytest.mark.parametrize("live", [False, True])
def test_destinations_precede_launch_and_are_not_repeated(
    exp: runs.Experiment,
    awere: Awere,
    operation: str,
    live: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    awere.plan(
        destination=[_destination("a.test"), _destination("b.test")],
        console=live,
        ended=ended(),
        stdout=[result()],
    )
    args = ["spec.json"] if operation == "run" else ["r0"]
    if operation in ("restore", "derive"):
        args.append("cp-1-1")
    launched = awere.directory / "launched"
    observed = []

    def record(warning: Warning, *args: object, **kwargs: object) -> None:
        assert isinstance(warning, runs.AwereNotice)
        observed.append((warning.notice.message, launched.exists()))

    expected = [("key k → a.test", False), ("key k → b.test", False)]
    with warnings.catch_warnings():
        warnings.simplefilter("always", runs.AwereNotice)
        monkeypatch.setattr(warnings, "showwarning", record)
        if live:
            with getattr(exp, "start_" + operation)(*args) as attempt:
                assert isinstance(next(attempt.events()), runs.EventStarted)
                assert observed == expected
                attempt.close_console()
                assert attempt.wait().state == "succeeded"
        else:
            assert getattr(exp, operation)(*args).state == "succeeded"
    assert launched.exists()
    assert observed == expected


@pytest.mark.parametrize("live", [False, True])
def test_destination_warning_as_error_prevents_launch(
    exp: runs.Experiment, awere: Awere, live: bool
) -> None:
    awere.plan(destination=[_destination("a.test")], stdout=[result()])
    with warnings.catch_warnings():
        warnings.simplefilter("error", runs.AwereNotice)
        with pytest.raises(runs.AwereNotice, match="credential_destination"):
            if live:
                with exp.start_run("spec.json") as attempt:
                    attempt.wait()
            else:
                exp.run("spec.json")
    assert not (awere.directory / "launched").exists()


def test_child_forwards_a_short_destination_line_while_still_running() -> None:
    import threading

    from awere_sdk._runs._process import Child

    observed = threading.Event()
    program = """
import sys
print("before", file=sys.stderr)
print(sys.argv[1], file=sys.stderr, flush=True)
sys.stdin.readline()
print("after", file=sys.stderr)
"""
    with warnings.catch_warnings():
        warnings.simplefilter("always", runs.AwereNotice)
        seen = []

        def capture(warning: Warning, *args: object, **kwargs: object) -> None:
            seen.append(str(warning))
            observed.set()

        warnings.showwarning = capture
        child = Child(
            [sys.executable, "-c", program, _destination("a.test")], None, stdin=True
        )
        try:
            assert observed.wait(5)
            assert child.process.poll() is None
        finally:
            child.stdin.close()
            assert child.finish() == (0, "before\nafter")
        assert seen == ["credential_destination: key k → a.test"]


@pytest.mark.parametrize(
    ("method", "verb", "source"),
    [
        ("plan_rerun", "rerun", {"run_id": "base"}),
        ("plan_restore", "restore", {"run_id": "base", "checkpoint": "cp-1-1"}),
        ("plan_derive", "derive", {"run_id": "base", "checkpoint": "cp-1-1"}),
    ],
)
def test_continuation_plans_use_attempt_options(
    exp: runs.Experiment,
    awere: Awere,
    method: str,
    verb: str,
    source: dict[str, str],
) -> None:
    awere.plan(
        stdout=[
            document(
                format="awere.cli.plan",
                version=1,
                operation=verb,
                source=source,
                changes=[],
                not_checked=["component startup"],
                lock={"format": "awere.lock"},
                lock_digest=LOCK,
                seed=7,
                instances={},
                connections=0,
                engineering={"workers": 1, "eager_advance": "never"},
                network=[],
                notices=[],
                references=[],
            )
        ]
    )
    args = ["base"]
    if "checkpoint" in source:
        args.append(source["checkpoint"])
    plan = getattr(exp, method)(
        *args, views="off", backend="bubblewrap", allow_path=["/data"]
    )
    assert plan.operation == verb and plan.source.run_id == "base"
    assert plan.source.checkpoint == source.get("checkpoint")
    assert plan.lock["format"] == "awere.lock"
    argv = awere.seen["argv"]
    assert argv[: 1 + len(args)] == [verb, *args]
    assert "--plan" in argv and "--json" in argv
    assert argv[argv.index("--views") + 1] == "off"
    assert argv[argv.index("--backend") + 1] == "bubblewrap"
    assert argv[argv.index("--allow-path") + 1] == "/data"
