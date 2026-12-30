"""The CLI parser, discovery, selectors and S11 semantics form one contract."""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from awere.base.refusal import Refused
from awere.cli import main
from awere.cli import parser as parser_module
from awere.cli.args import experiment_from, key_value, resolve_run
from awere.cli.entry import handler
from awere.cli.output import UsageError
from awere.cli.parser import build_parser
from awere.experiment.directory import Entry, Experiment

SPEC = Path(__file__).parents[2] / "spec/S11-command-line.md"


def leaves(parser: argparse.ArgumentParser) -> list[argparse.ArgumentParser]:
    """Every executable command: a parser without subcommands, and a group that runs
    by itself (`list`, which is `list runs`)."""
    children = [
        child
        for action in parser._actions
        if isinstance(action, argparse._SubParsersAction)
        for child in action.choices.values()
    ]
    runs_alone = children and parser.get_default("handler") is not None
    return [
        *([parser] if runs_alone or not children else []),
        *(leaf for child in children for leaf in leaves(child)),
    ]


def test_command_tables_fit_the_argument_binder() -> None:
    from awere_sdk._authoring.cli import parser as sdk_parser

    pending = [build_parser(), sdk_parser()]
    while pending:
        parser = pending.pop()
        operands = [action for action in parser._actions if not action.option_strings]
        for action in parser._actions:
            location = (parser.prog, action.dest)
            # SUPPRESS leaves the attribute absent instead of supplying a default.
            default = action.default
            if default is not argparse.SUPPRESS:
                assert action.type is None or not isinstance(default, str), location
            if action.option_strings:
                assert action.nargs in (None, 0), location
            elif isinstance(action, argparse._SubParsersAction):
                assert action.nargs == argparse.PARSER, location
                pending.extend(action.choices.values())
            else:
                assert action.nargs in (None, "?", "*", "+"), location
                if action.nargs in ("*", "+"):
                    assert action is operands[-1], location


def test_s11_points_to_the_generated_command_grammar() -> None:
    principles = SPEC.read_text().split("## 11.2 Conventions", 1)[0]
    assert (
        "[generated command reference](https://awere.dev/latest/reference/cli/awere/)"
        in principles
    )


def test_public_command_groups() -> None:
    parsers = leaves(build_parser())
    assert {p.prog.split()[1] for p in parsers} == {
        "init",
        "run",
        "rerun",
        "restore",
        "derive",
        "add",
        "show",
        "list",
        "read",
        "export",
        "import",
        "install",
        "remove",
        "gc",
        "component",
        "protocol",
        "schema",
        "release",
        "containment",
        "completion",
    }


def test_every_help_page_has_a_purpose_and_no_epilog() -> None:
    def check(parser: argparse.ArgumentParser) -> None:
        assert parser.description or parser._subparsers
        assert parser.epilog is None
        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                for child in action.choices.values():
                    check(child)

    check(build_parser())


@pytest.mark.parametrize(
    ("words", "grouped"),
    [
        (
            [],
            [
                ("Run a study", "init run rerun restore derive"),
                ("Look at results", "list read"),
                ("Run specs, components and data", "add show install remove gc"),
                ("Share results", "export import"),
                ("Sandbox", "containment"),
                ("Write components", "component release schema"),
                ("Implementers", "protocol"),
                ("Shell", "completion"),
            ],
        ),
        (
            ["read"],
            [
                ("What happened", "summary evidence trajectory views network progress"),
                ("Going back", "checkpoints lineage"),
                ("What went in", "spec"),
                ("Low level", "records object"),
            ],
        ),
    ],
)
def test_help_groups_commands_in_order(
    words: list[str],
    grouped: list[tuple[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("COLUMNS", "80")
    assert main([*words, "--help"]) == 0
    help_text = capsys.readouterr().out
    sections = help_text.strip().split("\n\n")
    headings_and_rows = [
        section.split("\n", 1) for section in sections if "\n" in section
    ]
    actual = [
        (heading.removesuffix(":"), re.findall(r"^  ([a-z]+)  +", rows, re.M))
        for heading, rows in headings_and_rows
        if heading.endswith(":") and heading != "options:"
    ]
    assert actual == [(heading, names.split()) for heading, names in grouped]


def test_an_unknown_command_is_a_usage_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["unknown-command"]) == 64
    error = capsys.readouterr().err
    assert "invalid choice" in error
    assert "unknown-command" in error


def test_an_unknown_option_is_a_usage_error(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["run", "spec", "--unknown-option"]) == 64
    error = capsys.readouterr().err
    assert "unrecognized arguments" in error
    assert "--unknown-option" in error


LIGHT = {
    "awere",
    "awere.base",
    "awere.base.canonical",
    "awere.base.digest",
    "awere.base.refusal",
    "awere.base.refusing",
    "awere.base.run_ids",
    "awere.base.terminal",
    "awere.cli._arguments",
    "awere.cli._colour",
    "awere.cli",
    "awere.cli.entry",
    "awere.cli.output",
    "awere.cli.parser",
    "awere.experiment",
    "awere.experiment.ids",
    "awere.version",
}
"""What `awere` imports before it runs a command: no run engine."""


@pytest.mark.parametrize(
    "words",
    [
        ["--help"],
        ["--version"],
        ["read", "summary", "--help"],
        ["component", "check", "--help"],
        ["run"],
        ["read", "summary", "--unknown"],
        ["unknown"],
    ],
)
def test_help_version_and_usage_errors_import_no_run_engine(words: list[str]) -> None:
    script = (
        "import sys; from awere.cli import main; main(sys.argv[1:]);"
        " print(sorted(m for m in sys.modules if m.startswith('awere')))"
    )
    done = subprocess.run(
        [sys.executable, "-c", script, *words], capture_output=True, text=True
    )
    imported = ast.literal_eval(done.stdout.splitlines()[-1])
    assert set(imported) <= LIGHT


def test_every_command_names_a_handler_that_exists() -> None:
    for parser in leaves(build_parser()):
        assert callable(handler(parser.get_default("handler"))), parser.prog


def test_the_command_table_repeats_the_values_of_their_owners() -> None:
    from awere.base.limits import DEFAULT_MAX_BYTES as PACKAGE_MAX_BYTES
    from awere.component_conformance import CHECKS
    from awere.experiment.named import COMMANDS
    from awere.image.store import DEFAULT_MAX_BYTES
    from awere.protocol_conformance import PROBE_ENTRY
    from awere.sandbox.check import backend_names

    assert parser_module.COMPONENT_CHECKS == CHECKS
    assert parser_module.NAMED_COMMANDS == COMMANDS
    assert parser_module.IMAGE_MAX_BYTES == DEFAULT_MAX_BYTES == PACKAGE_MAX_BYTES
    assert parser_module.PROBE_ENTRY == PROBE_ENTRY
    assert parser_module.SANDBOX_BACKENDS == backend_names()


def test_discovery_uses_nearest_marker_and_explicit_directory_wins(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    outer = Experiment.create(tmp_path / "outer")
    inner = Experiment.create(outer.path / "inner")
    deep = inner.path / "a" / "b"
    deep.mkdir(parents=True)
    monkeypatch.chdir(deep)
    monkeypatch.setenv("AWERE_EXPERIMENT", str(outer.path))
    assert experiment_from(None).path == inner.path
    assert experiment_from(outer.path).path == outer.path
    (inner.root / "experiment.json").write_text("{}")
    with pytest.raises(Refused) as caught:
        experiment_from(None)
    assert caught.value.refusal.code == "experiment_invalid"
    assert experiment_from(outer.path).path == outer.path


def test_outside_an_experiment_refuses_with_the_fix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AWERE_EXPERIMENT", str(tmp_path))
    assert main(["list"]) == 2
    assert (
        "use `-e DIR` or run inside an experiment directory" in capsys.readouterr().err
    )


def test_selector_deduplication_and_full_id_precedence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    experiment = Experiment.create(tmp_path / "study")
    first = "20261025T010101-01234567-arm-a"
    second = "20261025T010101-01234568-arm-a"
    third = "20261025T010101-01234569-" + first
    entries = [
        Entry(first, "sources", "checkpoint_file", tmp_path / "one"),
        Entry(first, "sources", "checkpoint_file", tmp_path / "two"),
    ]
    monkeypatch.setattr(experiment, "entries", lambda: iter(entries))
    assert resolve_run(experiment, "arm-a") == first
    assert resolve_run(experiment, first[:-6]) == first
    entries.extend(
        [
            Entry(second, "runs", "run_directory", tmp_path / "second"),
            Entry(third, "runs", "run_directory", tmp_path / "third"),
        ]
    )
    assert resolve_run(experiment, first) == first
    with pytest.raises(Refused) as caught:
        resolve_run(experiment, "arm-a")
    assert caught.value.refusal.code == "run_ambiguous"
    assert first in caught.value.refusal.why and second in caught.value.refusal.why
    with pytest.raises(Refused) as caught:
        resolve_run(experiment, "a")
    assert caught.value.refusal.code == "run_unknown"


def test_experiment_json_is_required_with_e_and_in_discovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A directory without experiment.json is not an experiment."""
    import json

    plain = tmp_path / "plain"
    for name in ("components", "runs", "sources"):
        (plain / name).mkdir(parents=True)
    capsys.readouterr()
    assert main(["list", "-e", str(plain), "--json"]) == 2
    (refusal,) = json.loads(capsys.readouterr().out)["refusals"]
    assert refusal["code"] == "experiment_not_found"
    assert "marker" in refusal["why"] and "awere init" in refusal["fix"]
    # Discovery from inside such a directory, with no experiment above it.
    monkeypatch.chdir(plain / "runs")
    with pytest.raises(Refused) as caught:
        experiment_from(None)
    assert caught.value.refusal.code == "experiment_not_found"
    # Inside an experiment, such a directory is passed by: the enclosing experiment
    # is used, and naming the inner directory with -e is refused.
    outer = Experiment.create(tmp_path / "outer")
    inner = outer.path / "analysis"
    (inner / "runs").mkdir(parents=True)
    monkeypatch.chdir(inner)
    assert experiment_from(None).path == outer.path
    with pytest.raises(Refused) as caught:
        experiment_from(inner)
    assert caught.value.refusal.code == "experiment_not_found"
    assert main(["list", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["format"] == "awere.cli.list"


def test_an_exact_name_wins_over_id_prefixes_with_a_notice(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A name that starts with digits stays selectable."""
    experiment = Experiment.create(tmp_path / "study")
    named = "20261025T010101-01234567-2026"
    other = "20261025T010102-01234568-arm"
    third = "20261026T010101-01234569"
    entries = [
        Entry(run_id, "runs", "run_directory", tmp_path / run_id)
        for run_id in (named, other, third)
    ]
    monkeypatch.setattr(experiment, "entries", lambda: iter(entries))
    notices: list[Any] = []
    assert resolve_run(experiment, "2026", notices.append) == named
    (notice,) = notices
    assert notice.code == "run_name_shadows_id_prefix"
    assert notice.subjects == (other, third)
    assert other in notice.message and third in notice.message
    # Without other prefix matches there is nothing to say.
    notices.clear()
    assert resolve_run(experiment, "arm", notices.append) == other
    assert notices == []
    # A longer prefix still reaches the others, and two runs of one name are ambiguous.
    assert resolve_run(experiment, "20261026", notices.append) == third
    entries.append(
        Entry(
            "20261027T010101-01234560-2026",
            "runs",
            "run_directory",
            tmp_path / "again",
        )
    )
    with pytest.raises(Refused) as caught:
        resolve_run(experiment, "2026", notices.append)
    assert caught.value.refusal.code == "run_ambiguous"
    assert notices == []


def test_export_refuses_latest_as_a_run_selector(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["export", "run", "@latest", "--out", "file"]) == 64
    assert "argument RUN:" in capsys.readouterr().err


def test_remove_views_refuses_the_confirmation_option(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["remove", "views", "run", "--confirm"]) == 64
    error = capsys.readouterr().err
    assert "unrecognized arguments" in error
    assert "--confirm" in error


def test_list_help_names_every_view_on_one_line(
    capsys: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COLUMNS", "80")
    assert main(["list", "--help"]) == 0
    lines = capsys.readouterr().out.splitlines()
    views = [p for p in leaves(build_parser()) if p.prog.startswith("awere list ")]
    assert len(views) == 7
    for view in views:
        name = view.prog.split()[-1]
        assert any(line.split(None, 1) == [name, view.description] for line in lines)


def test_every_list_view_writes_a_title_then_a_table(
    tmp_path: Path, capsys: Any
) -> None:
    Experiment.create(tmp_path, name="study")
    spec = tmp_path / "spec.json"
    spec.write_text(
        '{"format":"awere.run-spec","version":1,"components":{},"instances":{},'
        '"options":{"isolation":"debug"}}'
    )
    assert main(["add", "spec", "setup", str(spec), "-e", str(tmp_path)]) == 0
    capsys.readouterr()
    title = f"experiment {tmp_path} (study)"
    for view in ("runs", "specs", "changes", "components", "data", "schemas"):
        assert main(["list", view, "-e", str(tmp_path)]) == 0
        lines = capsys.readouterr().out.splitlines()
        assert lines[0] == title
        if view == "specs":
            assert lines[1].split() == ["NAME", "DIGEST"]
            assert lines[2].split()[0] == "setup"
        else:
            assert lines[1:] == ["  none"]


def test_components_list_by_name_then_semver(tmp_path: Path) -> None:
    from awere.base.lock.selectors import version_order
    from awere.cli.experiment_commands import _component_rows

    ordered = ["1.0.0-alpha", "1.0.0-alpha.1", "1.0.0-alpha.beta", "1.0.0-beta.2"]
    ordered += ["1.0.0-beta.11", "1.0.0-rc.1", "1.0.0", "1.2.0", "1.10.0", "2.0.0"]
    assert sorted(reversed(ordered), key=version_order) == ordered
    from awere.experiment.directory import Experiment
    from awere.experiment.index import ComponentRow, Index
    from awere.experiment.operations import list_pool, pool_name

    a, b, c = ("sha256:" + x * 64 for x in "abc")
    project = Experiment.create(tmp_path / "study")
    rows = [
        ComponentRow("s.room", "0.10.0", a),
        ComponentRow("s.room", "0.9.0", a),
        ComponentRow("s.attendee", "0.9.0", b),
    ]
    index = Index(components={(row.name, row.version): row for row in rows})
    project.index_path.write_bytes(index.to_bytes())
    for digest in (a, c):
        (project.pool.directory / pool_name(digest)).mkdir()
    entries = list_pool(project, "components")
    assert _component_rows(entries) == [
        ("COMPONENT", "VERSION", "STATE", "DIGEST"),
        ("s.attendee", "0.9.0", "absent", "sha256:" + "b" * 12),
        ("s.room", "0.9.0", "present", "sha256:" + "a" * 12),
        ("s.room", "0.10.0", "present", "sha256:" + "a" * 12),
        ("-", "-", "present", "sha256:" + "c" * 12),
    ]


def test_keys_accept_only_environment_variable_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_N4_KEY", "5e" * 32)
    assert key_value("TEST_N4_KEY") == "5e" * 32
    with pytest.raises(UsageError, match="must be ENV"):
        key_value("slot=TEST_N4_KEY")


def test_component_check_forwards_every_suite_option(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import awere.component_conformance as suite
    from awere.component_conformance.report import ComponentReport

    seen: dict[str, Any] = {}

    class Report(ComponentReport):
        def format(self, verbose: bool = False, **kwargs: object) -> str:
            seen["verbose"] = verbose
            return "ok"

    def check(target: Path, **options: Any) -> Report:
        seen.update(target=target, **options)
        return Report(("agent",))

    monkeypatch.setattr(suite, "check_scenario_file", check)
    monkeypatch.setenv("N4_CREDENTIAL", "private-value")
    scenario = tmp_path / "scenario.json"
    scenario.write_text("{}")
    work = tmp_path / "work"
    study = Experiment.create(tmp_path / "study").path
    assert (
        main(
            [
                "component",
                "check",
                str(scenario),
                "--schemas",
                str(tmp_path / "a-schemas"),
                "--schemas",
                str(tmp_path / "b-schemas"),
                "-e",
                str(study),
                "--subject",
                "agent",
                "--check",
                "declarations",
                "--check",
                "run",
                "--work",
                str(work),
                "-s",
                "9",
                "--timeout",
                "7.5",
                "--restore-points",
                "3",
                "--thorough",
                "--verbose",
                "--credential",
                "account=N4_CREDENTIAL",
                "--isolation",
                "L2",
                "--backend",
                "bubblewrap",
                "--allow-environment-mismatch",
                "--json",
            ]
        )
        == 0
    )
    assert seen == {
        "target": scenario,
        "subjects": ["agent"],
        "checks": ["declarations", "run"],
        "work": work,
        "seed": 9,
        "timeout": 7.5,
        "restore_points": 3,
        "thorough": True,
        "verbose": True,
        "credentials": {"account": "private-value"},
        "pins": {},
        "test_ca": None,
        "schemas": [tmp_path / "a-schemas", tmp_path / "b-schemas"],
        "experiment": study,
        "isolation": "L2",
        "backend": "bubblewrap",
        "allow_environment_mismatch": True,
    }
    assert "private-value" not in capsys.readouterr().out


def test_protocol_check_forwards_host_and_case_options_and_restores_timing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from shutil import copyfile

    import awere.protocol_conformance as suite
    from awere.protocol_conformance.peer import _environment

    for path in suite.DEFAULT_VECTORS.glob("*.json"):
        copyfile(path, tmp_path / path.name)

    original = {
        name: getattr(suite.TIMING, name) for name in ("receive", "call", "exit_grace")
    }
    seen: dict[str, Any] = {}

    class Report:
        ok = True

        def to_json(self) -> dict[str, Any]:
            return {"ok": True}

        def format(self, verbose: bool = False, **kwargs: object) -> str:
            seen["verbose"] = verbose
            return "ok"

    def check(setup: Any, **options: Any) -> Report:
        seen.update(setup=setup, **options)
        assert all(
            getattr(suite.TIMING, name) == value * 2 for name, value in original.items()
        )
        return Report()

    monkeypatch.setattr(suite, "run_suite", check)
    assert (
        main(
            [
                "protocol",
                "check",
                "--command",
                "host --flag",
                "--entry",
                "probe:Peer",
                "--bundle",
                str(tmp_path),
                "--environment",
                "A=a=b",
                "--vectors",
                str(tmp_path),
                "--case",
                "hello",
                "--case",
                "shutdown",
                "--jobs",
                "2",
                "--patience",
                "2",
                "--verbose",
            ]
        )
        == 0
    )
    setup = seen.pop("setup")
    assert setup.command == ("host", "--flag") and setup.entry == "probe:Peer"
    assert setup.bundle == tmp_path and setup.environment == {"A": "a=b"}
    environment = _environment(setup, tmp_path)
    assert environment["PATH"] == os.environ["PATH"]
    assert environment["A"] == "a=b"
    assert environment["AWERE_PROBE_BUNDLE"] == str(tmp_path)
    assert seen == {
        "vectors": tmp_path,
        "case": ["hello", "shutdown"],
        "jobs": 2,
        "verbose": True,
    }
    assert {name: getattr(suite.TIMING, name) for name in original} == original


def test_protocol_vectors_must_be_present(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from awere.protocol_conformance import DEFAULT_VECTORS

    assert main(["protocol", "check", "--list"]) == 0
    expected = capsys.readouterr().out
    assert "vector/messages/" in expected
    for path in (tmp_path / "absent", tmp_path):
        assert main(["protocol", "check", "--list", "--vectors", str(path)]) == 64
        assert "--vectors requires the file" in capsys.readouterr().err
    assert main(["protocol", "check", "--list", "--vectors", str(DEFAULT_VECTORS)]) == 0
    assert capsys.readouterr().out == expected


@pytest.mark.parametrize(
    ("words", "diagnosis"),
    [
        (["run", "spec", "--plan", "--jsonl"], "--plan writes one document"),
        (["rerun", "spec", "--unknown"], "unrecognized arguments: --unknown"),
        (["component", "check", "package", "--check", "made-up"], "invalid choice"),
    ],
)
def test_private_options_preserve_usage_errors(
    words: list[str], diagnosis: str, capsys: pytest.CaptureFixture[str]
) -> None:
    private = "PRIVATE_TEST_VALUE"
    flag = "--credential" if words[0] != "rerun" else "--key"
    value = f"provider={private}" if flag == "--credential" else private
    assert main([*words, f"{flag}={value}"]) == 64
    assert diagnosis in (error := capsys.readouterr().err)
    assert private not in error


@pytest.mark.parametrize(
    ("prefix", "operands", "flag"),
    [
        (["derive"], ["source", "cp-1-1"], ["-e", "experiment"]),
        (["restore"], ["source", "cp-1-1"], ["-e", "experiment"]),
        (["init"], ["experiment"], ["--name", "study"]),
        (["add", "spec"], ["spec", "input.json"], ["-e", "experiment"]),
        (["add", "change"], ["change", "input.json"], ["-e", "experiment"]),
        (["component", "check"], ["scenario.json"], ["--timeout", "2"]),
        (["read", "object"], ["source", "sha256:digest"], ["-o", "out"]),
        (["sdk", "check"], ["module:Component"], ["--awere", "command"]),
        (["sdk", "init"], ["project"], ["--source-only"]),
        (["sdk", "example"], ["turn-based", "directory"], ["--source-only"]),
        (["sdk", "pack"], ["project"], ["--gzip"]),
        (["sdk", "schema", "sync"], ["one@1", "two@1"], ["--from", "release"]),
    ],
)
def test_options_can_appear_between_or_after_operands(
    prefix: list[str], operands: list[str], flag: list[str]
) -> None:
    from awere_sdk._authoring.cli import parser as sdk_parser

    parser = sdk_parser() if prefix[0] == "sdk" else build_parser()
    command = prefix[1:] if prefix[0] == "sdk" else prefix
    expected = parser.parse_args([*command, *flag, *operands])
    for split in range(1, len(operands) + 1):
        assert (
            parser.parse_args([*command, *operands[:split], *flag, *operands[split:]])
            == expected
        )


def test_usage_error_uses_our_choice_text_and_plain_usage(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from awere_sdk._authoring.cli import parser as sdk_parser

    monkeypatch.setenv("PYTHON_COLORS", "1")
    with pytest.raises(SystemExit) as stopped:
        sdk_parser().parse_args(["init", "project", "--template", "missing"])
    assert stopped.value.code == 64
    error = capsys.readouterr().err
    assert error.startswith("usage: awere-sdk init ")
    assert "\x1b" not in error
    diagnosis = next(line for line in error.splitlines() if "invalid choice" in line)
    assert "--template" in diagnosis
    assert "'missing'" in diagnosis
    assert re.search(r"\bblank\b", diagnosis)
    assert re.search(r"\bturn-based\b", diagnosis)


@pytest.mark.parametrize("modes", [("recorded", "live"), ("live", "recorded")])
def test_duplicate_route_sources_refuse_before_planning(
    modes: tuple[str, str], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from awere.cli.run_commands import network_choice

    experiment = Experiment.create(tmp_path / "study")
    run_id, path = experiment.new_run_directory("original")
    from tests.support.run_fixture import paged_run

    paged_run(path, run_id, checkpoints=0)
    assert (
        main(
            [
                "rerun",
                run_id,
                "-e",
                str(experiment.path),
                "--plan",
                "--source",
                f"api={modes[0]}",
                "--source",
                f"api={modes[1]}",
            ]
        )
        == 64
    )
    assert "selects 'api' more than once" in capsys.readouterr().err
    args = build_parser().parse_args(
        ["rerun", run_id, "--source", "api=recorded", "--source", "other=live"]
    )
    assert network_choice(args).sources == {"api": "recorded", "other": "live"}


def test_read_help_and_usage_for_trajectory_and_progress(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    for command in ("trajectory", "progress"):
        assert main(["read", command, "--help"]) == 0
        help_text = capsys.readouterr().out
        assert "(RUN [-e DIR] | --path P)" in help_text
        if command == "trajectory":
            assert "Requires RUN" in help_text and "for --json" in help_text
        else:
            assert ".awere-ckpt" not in help_text
        assert main(["read", command, "sample", "--follow", "--json"]) == 64
        assert "--jsonl" in capsys.readouterr().err
    for operands in (["sample"], ["--path", str(tmp_path / "imported.awere-run")]):
        assert main(["read", "trajectory", *operands, "--lineage", "--follow"]) == 64
        assert "Wait for the run to end" in capsys.readouterr().err
    assert main(["read", "trajectory", "sample", "--json"]) == 64
    assert "--json requires --digest" in capsys.readouterr().err
    checkpoint = SPEC.parent / "vectors/exports/checkpoint-file-1.awere-ckpt"
    assert main(["read", "progress", "--path", str(checkpoint)]) == 64
    assert "checkpoint file has no history" in capsys.readouterr().err


@pytest.mark.parametrize("inside", [False, True])
def test_registry_tag_needs_a_digest_before_experiment_discovery(
    inside: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from awere.cli.image_commands import install_kind
    from awere.image import registry

    if inside:
        Experiment.create(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        registry, "Client", lambda *_: pytest.fail("contacted registry")
    )
    reference = "docker.io/library/python:3.12"
    assert main(["install", reference, "--json"]) == 2
    assert (
        json.loads(capsys.readouterr().out)["refusals"][0]["code"]
        == "image_digest_invalid"
    )
    path = Path(reference)
    path.mkdir(parents=True)
    assert install_kind(path) is None


@pytest.mark.parametrize("command", ["rerun", "restore", "derive"])
def test_source_help_states_the_default_and_misses(
    command: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main([command, "--help"]) == 0
    help_text = " ".join(capsys.readouterr().out.split())
    assert (
        "keep the lock's sources" if command == "restore" else "live for real routes"
    ) in help_text
    assert "cached goes live on a miss" in help_text
    assert "recorded stops the run on a miss" in help_text


def test_suites_have_no_second_executable_entry_point() -> None:
    import importlib.util

    for module in ("awere.component_conformance", "awere.protocol_conformance"):
        assert importlib.util.find_spec(module + ".__main__") is None


def test_event_table_schema_and_emitted_event_kinds_agree() -> None:
    import ast
    import json

    import awere.cli.foreground as foreground
    from tests.support.builtin_schemas import s11_cli_schema

    text = SPEC.read_text()
    event_table = text.split("| `kind` | When")[1].split("## 11.4")[0]
    documented = set(re.findall(r"^\| `([a-z_]+)` \|", event_table, re.M))
    schema = json.loads(s11_cli_schema().read_text(encoding="utf-8"))
    variants = schema["types"]["Event"]["variants"]
    tree = ast.parse(Path(foreground.__file__).read_text())
    emitted = {
        value.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Dict)
        for key, value in zip(node.keys, node.values, strict=True)
        if isinstance(key, ast.Constant)
        and key.value == "kind"
        and isinstance(value, ast.Constant)
    }
    assert documented == set(variants) == emitted


def test_renamed_directories_do_not_become_run_selectors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    experiment = Experiment.create(tmp_path / "study")
    run_id = "20261025T010101-01234567-base"
    invalid = tmp_path / "renamed"
    monkeypatch.setattr(
        experiment,
        "entries",
        lambda: iter([Entry("renamed", "runs", "run_directory", invalid)]),
    )
    monkeypatch.setattr(experiment, "renamed", lambda: [(invalid, run_id)])
    monkeypatch.setattr(experiment, "recorded_id", {invalid: run_id}.get)
    assert resolve_run(experiment, "base") == run_id
    with pytest.raises(Refused) as caught:
        resolve_run(experiment, "renamed")
    assert caught.value.refusal.code == "run_unknown"


def test_naming_a_run_opens_only_the_stores_it_matches(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    experiment = Experiment.create(tmp_path / "study")
    ids = [f"20261025T0101{n:02}-0123456{n % 8}-r{n:02}" for n in range(40)]
    entries = [Entry(i, "runs", "run_directory", tmp_path / i) for i in ids]
    opened: list[Path] = []

    def recorded_id(directory: Path) -> str:
        opened.append(directory)
        return directory.name

    monkeypatch.setattr(experiment, "entries", lambda: iter(entries))
    monkeypatch.setattr(experiment, "recorded_id", recorded_id)
    monkeypatch.setattr(experiment, "renamed", lambda: pytest.fail("every store read"))
    assert resolve_run(experiment, "r07") == ids[7]
    assert resolve_run(experiment, ids[9]) == ids[9]
    assert resolve_run(experiment, ids[3][:-1]) == ids[3]
    assert opened == [tmp_path / ids[7], tmp_path / ids[9], tmp_path / ids[3]]


@pytest.mark.parametrize("suite", ["component", "protocol"])
def test_suite_list_json_conforms_to_s11(
    suite: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import json

    from tests.support.cli_documents import check

    assert main([suite, "check", "--list", "--json"]) == 0
    document = json.loads(capsys.readouterr().out)
    check(document)
    assert document["checks" if suite == "component" else "cases"]


@pytest.mark.parametrize(
    "marker", ["dangling", "unreadable", "loop", "directory", "invalid"]
)
def test_broken_nearest_descriptor_refuses_without_selecting_outer(
    marker: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import json

    outer = Experiment.create(tmp_path / "outer")
    inner = Experiment.create(outer.path / "inner")
    descriptor = inner.root / "experiment.json"
    descriptor.unlink()
    target = tmp_path / "target.json"
    if marker == "dangling":
        descriptor.symlink_to(target)
    elif marker == "unreadable":
        import os

        descriptor.write_text('{"format":"awere.experiment","version":1}')
        original = os.open

        def open_descriptor(path: Any, *args: Any, **kwargs: Any) -> int:
            if path == descriptor:
                raise PermissionError("descriptor is unreadable")
            return original(path, *args, **kwargs)

        monkeypatch.setattr(os, "open", open_descriptor)
    elif marker == "loop":
        descriptor.symlink_to(descriptor.name)
    elif marker == "directory":
        descriptor.mkdir()
    else:
        descriptor.write_text("{}")
    deep = inner.path / "notes" / "deep"
    deep.mkdir(parents=True)
    monkeypatch.chdir(deep)
    for explicit in ((), ("-e", str(inner.path))):
        assert main(["list", *explicit, "--json"]) == 2
        refusal = json.loads(capsys.readouterr().out)["refusals"][0]
        assert refusal["code"] == "experiment_invalid"
        assert str(descriptor) in refusal["stopped"]
        assert "replace" in refusal["fix"]
    # An explicit valid experiment still overrides the broken nearest descriptor.
    assert main(["list", "-e", str(outer.path), "--json"]) == 0
    capsys.readouterr()
    assert list(outer.runs_directory.iterdir()) == []


def test_readable_descriptor_symlink_is_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    outer = Experiment.create(tmp_path / "outer")
    inner = Experiment.create(outer.path / "inner")
    descriptor = inner.root / "experiment.json"
    target = tmp_path / "descriptor.json"
    descriptor.rename(target)
    descriptor.symlink_to(target)
    deep = inner.path / "notes"
    deep.mkdir()
    monkeypatch.chdir(deep)
    with pytest.raises(Refused) as caught:
        experiment_from(None)
    assert caught.value.refusal.code == "experiment_invalid"


@pytest.mark.parametrize("selector", [".", "..", ".hidden"])
def test_dot_selectors_have_no_special_argument_rule(
    selector: str,
    tmp_path: Path,
) -> None:
    from awere.cli.parser import run_id_argument

    assert run_id_argument(selector) == selector
    with pytest.raises(Refused) as refused:
        resolve_run(Experiment.create(tmp_path / "study"), selector)
    assert refused.value.refusal.code == "run_unknown"


def test_current_documentation_uses_current_conformance_commands() -> None:
    root = SPEC.parents[1]
    paths = root.joinpath("docs").rglob("*.md")
    for path in paths:
        text = path.read_text()
        assert "awere conformance" not in text, path


def test_uninspectable_nearest_marker_refuses_without_walking_past_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    outer = Experiment.create(tmp_path / "outer")
    inner = Experiment.create(outer.path / "inner")
    descriptor = inner.root / "experiment.json"
    original = Path.stat

    def stat(path: Path, **kwargs: Any) -> Any:
        if path == descriptor:
            raise PermissionError("cannot inspect descriptor")
        return original(path, **kwargs)

    monkeypatch.setattr(Path, "stat", stat)
    monkeypatch.chdir(inner.path)
    with pytest.raises(Refused) as caught:
        experiment_from(None)
    assert caught.value.refusal.code == "experiment_invalid"
    assert str(descriptor) in caught.value.refusal.stopped
    assert "replace" in caught.value.refusal.fix
    assert experiment_from(outer.path).path == outer.path


@pytest.mark.parametrize("option", ["--credential", "--key", "--source-key"])
@pytest.mark.parametrize("canary", ["hf_SuperSecretToken123", "abcdef01" * 8])
@pytest.mark.parametrize("attached", [False, True])
def test_parser_errors_do_not_echo_private_option_arguments(
    option: str,
    canary: str,
    attached: bool,
    capsys: pytest.CaptureFixture[str],
) -> None:
    value = "api=" + canary if option == "--credential" else canary
    arguments = [f"{option}={value}"] if attached else [option, value]
    assert main(["list", *arguments]) == 64
    output = capsys.readouterr()
    assert canary.encode() not in (output.out + output.err).encode()
    assert (option if attached else "invalid choice") in output.err


@pytest.mark.parametrize(
    "words",
    [
        ["run", "spec.json"],
        ["rerun", "r"],
        ["restore", "r", "cp"],
        ["derive", "r", "cp"],
    ],
)
def test_probe_acceptance_is_repeatable_and_requires_an_id(words: list[str]) -> None:
    from awere.cli.run_commands import _sandbox

    options = build_parser().parse_args(
        words
        + [
            "--accept-probe-failure",
            "filesystem/write",
            "--accept-probe-failure",
            "process/signal",
        ]
    )
    assert _sandbox(options).accept_probe_failure == (
        "filesystem/write",
        "process/signal",
    )
    with pytest.raises(SystemExit) as error:
        build_parser().parse_args(words + ["--accept-probe-failure"])
    assert error.value.code == 64


@pytest.mark.parametrize("command", ["run", "restore", "derive"])
@pytest.mark.parametrize("word", ["x", "x.json", "./x", "d/x"])
def test_authored_input_arguments_are_parsed_by_form(
    command: str, word: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "x").touch()
    words = [word] if command == "run" else ["baseline", "cut", "-c", word]
    parsed = build_parser().parse_args([command, *words])
    argument = parsed.spec if command == "run" else parsed.changes
    assert argument == (word if word == "x" else Path(word))


def test_instance_keys_cannot_select_verbatim_records() -> None:
    from awere.cli.output import VERBATIM, document
    from tests.support.cli_documents import check

    body: dict[str, Any] = dict(
        run_id="r",
        state="failed",
        lock_digest="sha256:" + "a" * 64,
        counts=dict(batches=0, outputs=0, evidence=0),
        notices=[],
        failures={},
        logs={name: dict(exit_status=None, stderr_tail=["line"]) for name in VERBATIM},
    )
    check(document("run", body))
    check(document("event", dict(kind="ended", **body)))


@pytest.mark.parametrize(
    "words",
    [
        ["--resource", "disk=1"],
        ["--resource", "cpu=0"],
        ["--resource", "gpu=-1"],
        ["--resource", "memory_mib=0"],
        ["--resource", "cpu=1.5"],
        ["--resource", "gpu=true"],
        ["--resource", "gpu"],
        ["--resource", "gpu=1", "--resource", "gpu=2"],
        ["--network-package", "pkg", "--resource", "gpu=1"],
    ],
)
def test_containment_resource_usage(
    words: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["containment", "check", *words]) == 64
    message = capsys.readouterr().err
    assert "--resource" in message and "unrecognized arguments" not in message


def test_containment_resource_request(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from awere.sandbox import check
    from awere.sandbox.proberoot import ProbeRoot
    from awere.sandbox.probes import ProbeResult
    from tests.unit.test_sandbox_planning import Stand

    seen = []

    def suite(backend, profile, *args, **kwargs):
        seen.append((backend.name, profile.gpu, profile.rlimits.get("as")))
        return [
            ProbeResult("filesystem/example", "ok", "ok", gpu_mounts=("/dev/nvidia0",))
        ]

    monkeypatch.setattr(
        check, "BACKENDS", (Stand, lambda: Stand("apptainer", gpu=True))
    )
    monkeypatch.setattr(
        check, "probe_root", lambda: ProbeRoot(Path("/image"), "sha256:" + "b" * 64)
    )
    monkeypatch.setattr(check, "run_suite", suite)
    monkeypatch.setattr("awere.cli.containment_commands.more_groups", lambda: None)
    args = [
        "containment",
        "check",
        "--json",
        "--level",
        "L2",
        "--resource",
        "cpu=3",
        "--resource",
        "gpu=1",
        "--resource",
        "memory_mib=512",
    ]
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["gpu_mounts"] == ["/dev/nvidia0"]
    assert seen == [("apptainer", 1, 512 << 20)]
    assert main([*args, "--backend", "bubblewrap"]) == 2
    refusal = json.loads(capsys.readouterr().out)["refusals"][0]
    assert refusal["code"] == "isolation_unavailable"
    assert "no GPU capability" in refusal["why"]
    base = ["containment", "check", "--json"]
    assert main(base) == 0
    assert main([*base, "--resource", "gpu=0"]) == 0
    assert seen[1:] == [("bubblewrap", 0, 1024 << 20), ("bubblewrap", 0, None)]
