"""Shell completion: the walk of the parser and the names offered from disk."""

from __future__ import annotations

import argparse
import ast
import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from awere.cli import completion
from awere.cli.completion import Answer, complete, split_line, walk
from awere.cli.completion_commands import values
from awere.cli.output import checkpoint_rows
from awere.cli.parser import build_parser
from awere.experiment.directory import Experiment
from awere.runs import open_run
from tests.support.run_fixture import paged_run
from tests.unit.test_cli_contract import LIGHT

SDK_COPY = (
    Path(__file__).parents[2]
    / "packages/awere-sdk/src/awere_sdk/_authoring/completion.py"
)


def offered(words: list[str], *, describe: bool = False) -> Answer:
    position = walk(build_parser(), words)
    position.describe = describe
    return complete(position, values)


def names(words: list[str]) -> list[str]:
    return [value for value, _ in offered(words).words]


def ask(*arguments: str, cwd: Path) -> tuple[list[str], str]:
    """`awere __complete ...` as the script runs it: its lines and standard error."""
    done = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from awere.cli import main; sys.exit(main())",
            "__complete",
            *arguments,
        ],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.splitlines(), done.stderr


def groups(parser: argparse.ArgumentParser, path: tuple[str, ...] = ()) -> list[Any]:
    """Every parser with the words that choose it."""
    found = [(path, parser)]
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, child in action.choices.items():
                found += groups(child, (*path, name))
    return found


def test_every_command_and_option_of_the_parser_is_offered() -> None:
    for path, parser in groups(build_parser()):
        commands = names([*path, ""])
        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                assert commands == list(action.choices), path
        options = set(names([*path, "-"]))
        expected = {o for a in parser._actions for o in a.option_strings}
        assert options == expected, path
        for action in parser._actions:
            if action.option_strings and action.choices:
                given = [*path, action.option_strings[0], ""]
                assert names(given) == list(action.choices), given


@pytest.mark.parametrize("command", ["run", "derive", "restore", "rerun"])
def test_completion_offers_plan_unless_the_invocation_streams_json(
    command: str,
) -> None:
    assert "--plan" in names([command, "--pl"])
    assert "--plan" not in names([command, "--jsonl", "--pl"])
    assert "--jsonl" not in names([command, "--plan", "--json"])
    assert "--json" in names([command, "--plan", "--json"])


def test_a_tab_imports_no_run_engine(study: Experiment) -> None:
    script = (
        "import sys; from awere.cli import main; main(sys.argv[1:]);"
        " print(sorted(m for m in sys.modules if m.startswith('awere')), file=sys.stderr)"
    )
    for words in (["bash", "", "awere restore base "], ["zsh", "rerun", ""]):
        done = subprocess.run(
            [sys.executable, "-c", script, "__complete", *words],
            cwd=study.path,
            capture_output=True,
            text=True,
            check=True,
        )
        assert done.stdout.splitlines()[1:]
        imported = set(ast.literal_eval(done.stderr))
        assert imported <= LIGHT | {
            "awere.base.experiment_layout",
            "awere.base.sqlite_sidecars",
            "awere.cli.completion",
            "awere.cli.completion_commands",
            "awere.experiment.discovery",
            "awere.experiment.layout",
        }


def test_command_descriptions_are_their_help_lines() -> None:
    for path, parser in groups(build_parser()):
        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                expected = {
                    choice.dest: choice.help for choice in action._choices_actions
                }
                assert dict(offered([*path, ""]).words) == expected, path


def test_the_line_is_split_as_the_shell_splits_it() -> None:
    assert split_line("awere read summary ") == (["awere", "read", "summary", ""], "")
    assert split_line("awere show spec 'a b' \"c\\$\" d\\ e") == (
        ["awere", "show", "spec", "a b", "c$", "d e"],
        "d\\ e",
    )
    assert split_line("awere derive x --source net=li") == (
        ["awere", "derive", "x", "--source", "net=li"],
        "net=li",
    )
    assert split_line("awere show spec 'open quo")[0][-1] == "open quo"


def test_bash_gets_only_the_part_after_its_last_word_break() -> None:
    answer = Answer([("lab.room:Room", ""), ("provider=", ""), ("a b", "")])
    lines = completion._lines
    assert lines(answer, "lab.room:", "bash", "lab.room:", "") == ["words", "Room"]
    assert lines(answer, "pro", "bash", "pro", "pro") == ["words", "provider="]
    assert lines(answer, "provider=", "bash", "provider=", "") == ["words"]
    assert lines(answer, "a", "bash", "'a", "'a") == ["words", "a\\ b"]


@pytest.fixture
def study(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Experiment:
    experiment = Experiment.create(tmp_path / "study")
    for name, checkpoints in (("base", 2), ("other", 1), ("other", 1), (None, 1)):
        run_id, path = experiment.new_run_directory(name)
        paged_run(path, run_id, checkpoints=checkpoints)
    for kind in ("specs", "changes"):
        (experiment.root / kind).mkdir()
    (experiment.root / "specs" / "setup.json").write_text("{}")
    (experiment.root / "changes" / "slower.json").write_text("{}")
    monkeypatch.chdir(experiment.path)
    return experiment


def test_runs_are_offered_by_name_or_full_id(study: Experiment) -> None:
    ids = sorted(entry.run_id for entry in study.entries())
    by_id = {run for run in ids if not run.endswith("-base")}
    assert set(names(["read", "summary", ""])) == {"base", *by_id}
    assert set(names(["restore", ids[0][:6]])) == {"base", *ids}
    described = dict(offered(["rerun", ""], describe=True).words)
    assert described["base"].startswith("succeeded, started 20")


def test_removal_run_and_source_completion_are_scoped(study: Experiment) -> None:
    run = next(
        entry.run_id for entry in study.entries() if entry.run_id.endswith("-base")
    )
    imported = run.removesuffix("-base") + "-imported"
    (study.sources_directory / f"{imported}.awere-run").touch()
    assert names(["remove", "source", ""]) == ["imported"]
    assert names(["remove", "source", "imported", ""]) == []
    assert "base" in names(["remove", "views", ""])
    assert "imported" not in names(["remove", "run", ""])


def test_completion_uses_command_operands_and_the_nearest_experiment_marker(
    study: Experiment, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from awere.runs import export

    entry = next(entry for entry in study.entries() if entry.run_id.endswith("-base"))
    outside = tmp_path / "imported.awere-run"
    export(entry.path, outside)
    experiment = Experiment.create(study.path / "nested")
    imported = experiment.sources_directory / f"{entry.run_id}.awere-run"
    outside.replace(imported)
    monkeypatch.chdir(experiment.path)
    assert names(["derive", ""]) == ["base"]
    assert names(["export", "run", ""]) == []
    assert names(["derive", "base", ""]) == ["cp-1-2", "cp-1-1"]
    assert names(["read", "object", "--path", str(imported), ""]) == []

    misplaced = study.path / "wrong"
    misplaced.mkdir()
    (misplaced / "experiment.json").write_text(
        '{"format":"awere.experiment","version":1}'
    )
    for words in (["bash", "", "awere read summary "], ["zsh", "read", "summary", ""]):
        suggestions, stderr = ask(*words, cwd=misplaced)
        assert suggestions == ["words"] and not stderr


def test_checkpoints_of_the_run_on_the_line_newest_first(study: Experiment) -> None:
    run = next(e.path for e in study.entries() if e.run_id.endswith("base"))
    with open_run(run) as history:
        timebase = history.lock().timebase
        expected = [
            (info.name, checkpoint_rows([info], timebase)[0].split("  ")[1])
            for info in history.checkpoints()
        ][::-1]
    assert len(expected) == 2
    for words in (
        ["restore", "base", ""],
        ["derive", "-e", str(study.path), "base", ""],
        ["read", "checkpoints", "base", ""],
        ["read", "checkpoints", "--path", str(run), ""],
        ["export", "checkpoint", "base", ""],
    ):
        assert offered(words, describe=True).words == expected, words
    assert names(["read", "checkpoints", "base", "cp-1-1", ""]) == []


def test_instances_saved_inputs_and_components(study: Experiment) -> None:
    run = next(e.path for e in study.entries() if e.run_id.endswith("base"))
    with open_run(run) as history:
        instances = list(history.lock().instances)
    assert names(["export", "directory", "base", ""]) == instances
    assert names(["read", "evidence", "base", "--instance", ""]) == instances
    assert names(["show", "spec", ""]) == ["setup"]
    assert names(["remove", "change", ""]) == ["slower"]
    spec = offered(["run", ""])
    assert spec.files and [n for n, _ in spec.words] == ["setup"]
    assert names(["derive", "base", "x", "-c", ""]) == ["slower"]
    index = json.loads(study.index_path.read_text())
    index["components"] = [
        {
            "name": "lab.room",
            "version": "1.0.0",
            "digest": "sha256:" + "0" * 64,
        }
    ]
    index["data"] = [{"digest": "sha256:" + "1" * 64, "names": ["corpus"]}]
    study.index_path.write_text(json.dumps(index))
    assert names(["remove", "component", ""]) == ["lab.room", "lab.room@1.0.0"]
    assert names(["remove", "data", ""]) == ["corpus", "sha256:" + "1" * 64]


def test_show_completes_installed_schema_selectors(tmp_path: Path) -> None:
    study = Experiment.create(tmp_path).path
    pool = study / ".awere" / "schemas"
    for schema, versions in (("unit.single", ("1.0",)), ("unit.multi", ("1.0", "1.1"))):
        directory = pool / schema
        directory.mkdir(parents=True)
        for version in versions:
            (directory / f"{version}.json").touch()
    assert set(names(["show", "schema", "-e", str(study), "unit."])) == {
        "unit.single",
        "unit.single@1.0",
        "unit.multi@1.0",
        "unit.multi@1.1",
    }


def test_components_schemas_and_credentials_from_the_line(tmp_path: Path) -> None:
    release = tmp_path / "release"
    release.mkdir()
    (release / "awere-release.json").write_text(
        json.dumps(
            {
                "components": ["room", "attendee"],
                "schemas": [
                    {"id": "lab.turn", "version": "1.0"},
                    {"id": "lab.turn", "version": "1.1"},
                    {"id": "lab.note", "version": "2.0"},
                ],
            }
        )
    )
    assert names(["install", str(release), "--component", ""]) == ["room", "attendee"]
    validate = ["schema", "validate", str(release)]
    assert names([*validate, ""]) == ["lab.turn", "lab.note"]
    assert names([*validate, "lab.turn", ""]) == ["1.0", "1.1"]
    assert offered([*validate, "lab.turn", "1.0", ""]).files
    assert names([*validate, "lab.turn", "1.0", "v.json", "lab.note", ""]) == ["2.0"]
    spec = tmp_path / "spec.json"
    spec.write_text(
        json.dumps(
            {
                "format": "awere.run-spec",
                "version": 1,
                "components": {"lab.room": "1.0.0"},
                "instances": {"room": {"component": "lab.room"}},
                "options": {"isolation": "debug", "seed": 1},
                "credential_identities": {"provider": {}},
            }
        )
    )
    assert names(["run", str(spec), "--credential", ""]) == ["provider="]


def test_model_drafts_complete_the_key_only_for_the_live_route() -> None:
    drafts = SDK_COPY.parent / "examples/model-bot/drafts"
    assert names(["run", str(drafts / "model-live.json"), "--credential", ""]) == [
        "provider="
    ]
    assert names(["run", str(drafts / "model-recorded.json"), "--credential", ""]) == []


def test_values_without_names_are_files_or_nothing(tmp_path: Path) -> None:
    assert offered(["import", ""]) == Answer(
        files=True, file_suffixes=(".awere-run", ".awere-ckpt")
    )
    assert offered(["read", "object", "--path", ""]) == offered(["import", ""])
    assert offered(["init", "copy", "--from", ""]) == Answer(
        files=True, file_suffixes=(".awere-exp",)
    )
    assert offered(["run", "x.json", "--seed", ""]) == Answer()
    assert offered(["export", "run", "x", "--key", ""]) == Answer()
    assert offered(["containment", "check", "--network-package", ""]).files
    assert "--level" not in names(
        ["containment", "check", "--network-package", "pkg", "-"]
    )
    assert "--network-package" not in names(
        ["containment", "check", "--level", "L2", "-"]
    )


def test_reading_writes_nothing_waits_for_nothing_and_never_errs(
    study: Experiment,
) -> None:
    run = next(e.path for e in study.entries() if e.run_id.endswith("base"))

    def tree() -> dict[Path, tuple[int, int]]:
        return {
            p: (p.stat().st_mtime_ns, p.stat().st_size) for p in study.path.rglob("*")
        }

    before = tree()
    for line in (
        "awere rerun ",
        "awere restore base ",
        "awere read views base --instance ",
    ):
        lines, errors = ask("bash", "", line, cwd=study.path)
        assert lines[1:] and errors == "", line
    assert ask("zsh", "restore", "", cwd=study.path)[0][1:]
    assert tree() == before
    # A run in progress: a writer holds its database and the experiment's lock.
    writer = sqlite3.connect(run / "store/metadata.sqlite", isolation_level=None)
    writer.execute("PRAGMA journal_mode = WAL")
    writer.execute("BEGIN IMMEDIATE")
    try:
        with study.lock("exclusive"):
            lines, errors = ask("zsh", "restore", "base", "", cwd=study.path)
        assert lines[1:] and errors == ""
    finally:
        writer.execute("ROLLBACK")
        writer.close()
    # A damaged record offers nothing and prints nothing.
    (run / "store/metadata.sqlite").write_bytes(b"not a database")
    for line in ("awere restore base ", "awere read summary base --instance "):
        assert ask("bash", "", line, cwd=study.path) == (["words"], "")


def test_untrusted_names_are_quoted_and_control_characters_left_out(
    study: Experiment,
) -> None:
    hostile = [
        "$(touch pwned)",
        "`touch pwned`",
        "two words",
        'it\'s "q"',
        "line\nbreak",
    ]
    for name in hostile:
        (study.root / "specs" / f"{name}.json").write_text("{}")
    lines, _ = ask("bash", "", "awere show spec ", cwd=study.path)
    assert "line" not in "".join(lines[1:])
    assert "\\$\\(touch\\ pwned\\)" in lines and "\\`touch\\ pwned\\`" in lines
    assert "two\\ words" in lines and 'it\\\'s\\ \\"q\\"' in lines
    lines, _ = ask("zsh", "show", "spec", "", cwd=study.path)
    assert "$(touch pwned)\t$(touch pwned)" in lines
    assert not any("break" in line for line in lines)
    assert not (study.path / "pwned").exists()


def test_containment_resource_completion() -> None:
    base = ["containment", "check"]
    assert names([*base, "--resource", ""]) == ["cpu=", "gpu=", "memory_mib="]
    after = [*base, "--resource", "cpu=2"]
    assert names([*after, "--resource", ""]) == ["gpu=", "memory_mib="]
    assert "--resource" in names([*after, "-"])
    assert "--network-package" not in names([*after, "-"])
    assert "--resource" not in names([*base, "--network-package", "pkg", "-"])
