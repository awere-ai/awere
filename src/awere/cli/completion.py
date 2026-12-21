"""Shell completion of an argparse command line, for bash and zsh.

`script` is the short static script that a shell loads. At Tab it runs the program
on PATH as `PROGRAM __complete SHELL ...`, so a new version or environment needs no
new script, and offers what that prints. `complete` walks the program's own parser
to the word at the cursor: a command, an option, a fixed choice, or a value that
the program's `values` function names. It never raises: a failure offers nothing.
A candidate that ends with `=` (`ID=`) is completed without a space after it.

Protocol: bash passes its current word and the command line up to the cursor; zsh
passes the words before the cursor and the current one, unquoted. The answer is the
line `words` or `files` (optionally followed by allowed suffixes), then one candidate per line,
for zsh followed by a tab and the text to display.

Two distributions carry this file; a test keeps the copies equal.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

HIDDEN = "__complete"
"""The first argument that asks for candidates instead of running a command."""
_UNSAFE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_BASH = """\
# bash completion for {prog}; load it with: source <({prog} completion bash)
if [ -n "${{ZSH_VERSION-}}" ]; then
    echo "{prog}: this is the bash script; in zsh run: source <({prog} completion zsh)" >&2
    return 1 2>/dev/null || exit 1
fi
{func}() {{
    local -a reply suffixes
    local file suffix
    COMPREPLY=()
    command -v {prog} >/dev/null 2>&1 || return 0
    mapfile -t reply < <({prog} {hidden} bash "${{COMP_WORDS[COMP_CWORD]}}" \\
        "${{COMP_LINE:0:COMP_POINT}}" 2>/dev/null)
    case ${{reply[0]-}} in
    words) COMPREPLY=("${{reply[@]:1}}") ;;
    files|files[[:space:]]*)
        compopt -o filenames 2>/dev/null
        read -r -a suffixes <<< "${{reply[0]#files}}"
        COMPREPLY=("${{reply[@]:1}}")
        while IFS= read -r file; do
            if [[ ${{#suffixes[@]}} == 0 || -d "$file" ]]; then
                COMPREPLY+=("$file")
                continue
            fi
            for suffix in "${{suffixes[@]}}"; do
                if [[ $file == *"$suffix" ]]; then
                    COMPREPLY+=("$file")
                    break
                fi
            done
        done < <(compgen -f -- "${{COMP_WORDS[COMP_CWORD]}}")
        ;;
    esac
    [[ ${{COMPREPLY[0]-}} == *= ]] && compopt -o nospace 2>/dev/null
    return 0
}}
complete -F {func} {prog}
"""
_ZSH = """\
#compdef {prog}
# zsh completion for {prog}: put this file on $fpath as _{prog},
# or load it with: source <({prog} completion zsh)
{func}() {{
    local -a reply values shown suffix endings
    local line
    (( $+commands[{prog}] )) || return 1
    reply=("${{(@f)$({prog} {hidden} zsh "${{(@Q)words[2,CURRENT-1]}}" \\
        "${{(Q)PREFIX}}" 2>/dev/null)}}")
    for line in "${{(@)reply[2,-1]}}"; do
        values+=("${{line%%$'\\t'*}}")
        shown+=("${{line#*$'\\t'}}")
    done
    [[ ${{values[1]-}} == *= ]] && suffix=(-S '')
    (( $#values )) && compadd "${{suffix[@]}}" -l -d shown -a values
    case ${{reply[1]-}} in
    files) _files ;;
    files[[:space:]]*)
        endings=(${{=reply[1]}})
        _files -g "*(${{(j:|:)endings[2,-1]}})"
        ;;
    esac
    return 0
}}
if [[ $zsh_eval_context[-1] == loadautofunc ]]; then
    {func} "$@"
else
    compdef {func} {prog}
fi
"""


@dataclass
class Position:
    """Where the cursor is: the command chosen, what the line gives, and the
    argument whose value the current word is (None for a command or an option)."""

    parser: argparse.ArgumentParser
    word: str
    given: dict[str, list[str]] = field(default_factory=dict)
    action: argparse.Action | None = None
    index: int = 0
    """The current word's place among the values of `action`."""
    describe: bool = False
    """Whether the shell shows descriptions (zsh)."""


@dataclass
class Answer:
    """Candidates with their descriptions, and whether file names are also offered."""

    words: list[tuple[str, str]] = field(default_factory=list)
    files: bool = False
    file_suffixes: tuple[str, ...] = ()


type Values = Callable[[Position], Answer | None]


def script(prog: str, shell: str) -> str:
    """The completion script of the program `prog` for `shell` (bash or zsh)."""
    template = _BASH if shell == "bash" else _ZSH
    func = "_" + re.sub(r"\W", "_", prog)
    return template.format(prog=prog, func=func, hidden=HIDDEN)


def main(
    parser: argparse.ArgumentParser, arguments: Sequence[str], values: Values
) -> int:
    """Answer `PROGRAM __complete SHELL ...` on standard output; always 0."""
    try:
        shell, *rest = arguments
        if shell == "bash":
            current, line = rest
            words, typed = split_line(line)
            words = words[1:] or [""]
        else:
            words, current, typed = [*rest] or [""], "", ""
        position = walk(parser, words)
        position.describe = shell == "zsh"
        answer = complete(position, values)
        sys.stdout.write(
            "\n".join(_lines(answer, position.word, shell, typed, current)) + "\n"
        )
    except Exception:  # noqa: BLE001 - a Tab never prints an error
        pass
    return 0


def split_line(line: str) -> tuple[list[str], str]:
    """The words of a command line, unquoted as the shell would, and the last word as
    typed. An open quote or a trailing space leaves an incomplete or empty last word."""
    words: list[str] = []
    word: list[str] = []
    start: int | None = None
    quote = ""
    i = 0
    while i < len(line):
        c = line[i]
        if quote == "'":
            if c == "'":
                quote = ""
            else:
                word.append(c)
        elif quote == '"':
            if c == '"':
                quote = ""
            elif c == "\\" and line[i + 1 : i + 2] in ('"', "\\", "$", "`"):
                i += 1
                word.append(line[i])
            else:
                word.append(c)
        elif c in " \t\n":
            if start is not None:
                words.append("".join(word))
                word, start = [], None
        else:
            start = i if start is None else start
            if c in "'\"":
                quote = c
            elif c == "\\":
                i += 1
                word.append(line[i : i + 1])
            else:
                word.append(c)
        i += 1
    words.append("".join(word))
    return words, "" if start is None else line[start:]


def _takes_value(action: argparse.Action) -> bool:
    return action.nargs != 0


def _subcommands(parser: argparse.ArgumentParser) -> argparse._SubParsersAction | None:
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return action
    return None


def _slot(
    parser: argparse.ArgumentParser, number: int
) -> tuple[argparse.Action | None, int]:
    """The positional argument that takes the positional word `number`, and the
    word's place among its values."""
    start = 0
    for action in parser._actions:
        if action.option_strings or isinstance(action, argparse._SubParsersAction):
            continue
        if action.nargs in ("*", "+"):
            return action, number - start
        if number == start:
            return action, 0
        start += 1
    return None, 0


def walk(parser: argparse.ArgumentParser, words: Sequence[str]) -> Position:
    """Follow the words before the cursor through the parser; the last word is the
    current one."""
    *done, word = words
    given: dict[str, list[str]] = {}
    pending: argparse.Action | None = None
    number = 0
    options = True
    for token in done:
        if pending is not None:
            given.setdefault(pending.dest, []).append(token)
            pending = None
        elif token == "--" and options:
            options = False
        elif options and token.startswith("-") and token != "-":
            name, equals, value = token.partition("=")
            action = parser._option_string_actions.get(name)
            if action is None:
                continue
            if not _takes_value(action):
                given.setdefault(action.dest, []).append("")
            elif equals:
                given.setdefault(action.dest, []).append(value)
            else:
                pending = action
        elif (group := _subcommands(parser)) is not None and token in group.choices:
            parser, number = group.choices[token], 0
        else:
            action, _ = _slot(parser, number)
            if action is not None:
                given.setdefault(action.dest, []).append(token)
            number += 1
    position = Position(parser, word, given)
    if pending is not None:
        position.action = pending
        position.index = len(given.get(pending.dest, []))
    elif not (options and word.startswith("-")) and _subcommands(parser) is None:
        position.action, position.index = _slot(parser, number)
    return position


def complete(position: Position, values: Values) -> Answer:
    """The candidates of the current word."""
    parser, action, word = position.parser, position.action, position.word
    if action is not None:
        if action.choices is not None:
            return Answer([(str(choice), "") for choice in action.choices])
        found = values(position)
        if found is not None:
            if action.nargs == "+" and action.dest == "selectors":
                selected = set(position.given.get(action.dest, ()))
                return Answer(
                    [
                        (value, description)
                        for value, description in found.words
                        if value not in selected
                    ],
                    files=found.files,
                    file_suffixes=found.file_suffixes,
                )
            return found
        return Answer(files=action.type is Path)
    if word.startswith("-"):
        if "=" in word:
            return Answer()
        excluded = {
            option
            for group in parser._mutually_exclusive_groups
            if any(member.dest in position.given for member in group._group_actions)
            for option in group._group_actions
        }
        incompatible = {
            option
            for selected, option in (
                ("plan", "jsonl"),
                ("jsonl", "plan"),
                ("network_package", "resource"),
                ("resource", "network_package"),
            )
            if selected in position.given
        }
        offered = []
        for option in parser._actions:
            if (
                option.help == argparse.SUPPRESS
                or not option.option_strings
                or option.dest in incompatible
            ):
                continue
            if option in excluded and option.dest not in position.given:
                continue
            if option.dest in position.given and not isinstance(
                option, argparse._AppendAction
            ):
                continue
            offered += [(name, option.help or "") for name in option.option_strings]
        return Answer(offered)
    group = _subcommands(parser)
    if group is not None:
        helps = {choice.dest: choice.help or "" for choice in group._choices_actions}
        return Answer([(name, helps.get(name, "")) for name in group.choices])
    return Answer()


def _quoted(text: str) -> str:
    """`text` with a backslash before each character that the shell would read."""
    return re.sub(r"([^\w@%+=:,./-])", r"\\\1", text)


def _lines(
    answer: Answer, word: str, shell: str, typed: str, current: str
) -> list[str]:
    """The answer as the script reads it. Names from disk are untrusted: one with a
    control character is left out, and bash gets each word quoted."""
    lines = [" ".join(("files", *answer.file_suffixes)) if answer.files else "words"]
    words = [
        (value, _UNSAFE.sub("", description))
        for value, description in answer.words
        if not _UNSAFE.search(value)
    ]
    if shell == "zsh":
        width = max((len(value) for value, _ in words), default=0)
        for value, description in words:
            shown = f"{value:<{width}}  -- {description}" if description else value
            lines.append(f"{value}\t{shown}")
        return lines
    # Bash splits the word at `=` and `:` (COMP_WORDBREAKS) and replaces only the
    # part after the last of them, its current word.
    cut = len(typed) - len(current) if typed.endswith(current) else 0
    for value, _ in words:
        if not value.startswith(word):
            continue
        text = value if answer.files else _quoted(value)
        if text.startswith(typed[:cut]) and text[cut:]:
            lines.append(text[cut:])
    return lines
