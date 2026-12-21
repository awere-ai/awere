"""`awere-sdk` completion: its commands, options and names."""

from __future__ import annotations

import argparse

from awere_sdk._authoring import cli, completion


def offered(words: list[str]) -> completion.Answer:
    return completion.complete(completion.walk(cli.parser(), words), cli._values)


def test_every_command_and_option_is_offered() -> None:
    def check(parser: argparse.ArgumentParser, path: list[str]) -> None:
        names = {value for value, _ in offered([*path, "-"]).words}
        assert names == {o for a in parser._actions for o in a.option_strings}, path
        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                commands = [value for value, _ in offered([*path, ""]).words]
                assert commands == list(action.choices), path
                for name, child in action.choices.items():
                    check(child, [*path, name])

    check(cli.parser(), [])


def test_examples_templates_and_paths() -> None:
    assert [n for n, _ in offered(["example", ""]).words] == list(cli.EXAMPLES)
    assert offered(["example", "meeting", ""]).files
    assert offered(["init", "--template", ""]).words
    assert offered(["init", ""]).files
    assert offered(["pack", ""]).files
    assert offered(["probe", ""]).files


def test_pack_completes_classes_from_the_selected_project(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.chdir(tmp_path)
    assert cli.main(["init", "chess"]) == 0
    assert offered(["pack", "chess", "--component", ""]).words == [
        ("chess.chess:Chess", "")
    ]


def test_the_command_prints_a_script(capsys) -> None:
    assert cli.main(["completion", "zsh"]) == 0
    assert capsys.readouterr().out.startswith("#compdef awere-sdk\n")
    assert cli.main(["__complete", "bash", "ex", "awere-sdk ex"]) == 0
    assert capsys.readouterr().out == "words\nexample\n"
