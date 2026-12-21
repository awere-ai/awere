"""Completion in real bash and zsh: the scripts that `awere completion` prints, driven
through the shells' completion functions and through a terminal."""

from __future__ import annotations

import os
import pty
import re
import select
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from awere.experiment.directory import Experiment

BIN = Path(sys.executable).parent
HOSTILE = ["$(touch pwned)", "`touch pwned`", "two words", 'it\'s "q"', "x\ny"]


def shell(name: str) -> str:
    found = shutil.which(name)
    if found is None:
        pytest.skip(f"{name} is not installed")
    return found


def environment(tmp_path: Path, *, awere: bool = True) -> dict[str, str]:
    path = f"{BIN}:/usr/bin:/bin" if awere else "/usr/bin:/bin"
    return os.environ | {"PATH": path, "HOME": str(tmp_path), "TERM": "dumb"}


def script(tmp_path: Path, which: str) -> Path:
    path = tmp_path / f"awere.{which}"
    done = subprocess.run(
        [BIN / "awere", "completion", which], capture_output=True, text=True, check=True
    )
    path.write_text(done.stdout)
    return path


@pytest.fixture
def study(tmp_path: Path) -> Path:
    experiment = Experiment.create(tmp_path / "study")
    for kind in ("specs", "changes"):
        (experiment.root / kind).mkdir()
    for name in ["setup", *HOSTILE]:
        (experiment.root / "specs" / f"{name}.json").write_text("{}")
    (experiment.root / "changes" / "slower.json").write_text("{}")
    return experiment.path


BASH = """
source "$1"; shift
COMP_LINE="$*"; COMP_POINT=${#COMP_LINE}
read -ra COMP_WORDS <<< "$COMP_LINE"
[[ $COMP_LINE == *" " ]] && COMP_WORDS+=("")
COMP_CWORD=$(( ${#COMP_WORDS[@]} - 1 ))
_awere
for word in "${COMPREPLY[@]}"; do
    eval "set -- $word"
    printf '%s\\0' "$1"
done
"""


def bash(
    tmp_path: Path, cwd: Path, line: str, *, awere: bool = True
) -> tuple[list[str], str]:
    """The words that bash completes `line` with, read back as the shell reads them."""
    done = subprocess.run(
        [shell("bash"), "--norc", "-c", BASH, "bash", script(tmp_path, "bash"), line],
        cwd=cwd,
        env=environment(tmp_path, awere=awere),
        capture_output=True,
        text=True,
    )
    return done.stdout.split("\0")[:-1], done.stderr


ZSH = """
autoload -U compinit && compinit -u -d "$HOME/.zcompdump"
source "$1"; shift
compadd() { print -rn -- "${(@pj:\\0:)${(P)${@[-1]}}}"; print -rn -- $'\\0'; }
_files() {
    if (( $# )); then print -rn -- "$2"$'\\0'
    else print -rn -- $'<files>\\0'
    fi
}
words=("$@"); CURRENT=$#; PREFIX=${words[-1]}
_awere
"""


def zsh(tmp_path: Path, cwd: Path, *words: str) -> tuple[list[str], str]:
    """The values that zsh's completion function hands to `compadd`."""
    done = subprocess.run(
        [
            shell("zsh"),
            "-f",
            "-c",
            ZSH,
            "zsh",
            script(tmp_path, "zsh"),
            "awere",
            *words,
        ],
        cwd=cwd,
        env=environment(tmp_path),
        capture_output=True,
        text=True,
    )
    return [word for word in done.stdout.split("\0") if word], done.stderr


def test_bash_completes_commands_names_and_files(tmp_path: Path, study: Path) -> None:
    assert bash(tmp_path, study, "awere li")[0] == ["list"]
    assert "specs" in bash(tmp_path, study, "awere list ")[0]
    assert bash(tmp_path, study, "awere show change ")[0] == ["slower"]
    assert bash(tmp_path, study, "awere remove change ")[0] == ["slower"]
    assert bash(tmp_path, study, "awere remove change slower ")[0] == []
    (study / "slow.json").write_text("{}")
    assert bash(tmp_path, study, "awere derive x y -c slo")[0] == [
        "slower",
        "slow.json",
    ]


def test_bash_reads_untrusted_names_back_exactly_and_runs_none(
    tmp_path: Path, study: Path
) -> None:
    found, errors = bash(tmp_path, study, "awere show spec ")
    assert errors == ""
    assert sorted(found) == sorted(["setup", *HOSTILE[:-1]])
    assert not (study / "pwned").exists()


def test_bash_completes_shared_file_suffixes(tmp_path: Path, study: Path) -> None:
    for suffix in (".awere-ckpt", ".awere-exp", ".awere-run", ".txt"):
        (study / f"shared{suffix}").touch()
    (study / "shared-dir").mkdir()
    for command in ("awere import shared", "awere read summary --path shared"):
        assert set(bash(tmp_path, study, command)[0]) == {
            "shared-dir",
            "shared.awere-ckpt",
            "shared.awere-run",
        }
    assert set(bash(tmp_path, study, "awere init clone --from shared")[0]) == {
        "shared-dir",
        "shared.awere-exp",
    }


def test_bash_without_awere_on_path_offers_nothing_quietly(
    tmp_path: Path, study: Path
) -> None:
    assert bash(tmp_path, study, "awere li", awere=False) == ([], "")


def test_zsh_hands_names_to_compadd_and_files_to_files(
    tmp_path: Path, study: Path
) -> None:
    assert zsh(tmp_path, study, "list", "")[0] == [
        "runs",
        "specs",
        "changes",
        "components",
        "data",
        "schemas",
        "images",
    ]
    assert zsh(tmp_path, study, "remove", "change", "")[0] == ["slower"]
    found, errors = zsh(tmp_path, study, "show", "spec", "")
    assert errors == ""
    assert sorted(found) == sorted(["setup", *HOSTILE[:-1]])
    assert zsh(tmp_path, study, "derive", "x", "y", "-c", "")[0] == [
        "slower",
        "<files>",
    ]
    assert zsh(tmp_path, study, "import", "")[0] == ["*(.awere-run|.awere-ckpt)"]
    assert zsh(tmp_path, study, "init", "clone", "--from", "")[0] == ["*(.awere-exp)"]
    assert not (study / "pwned").exists()


class Terminal:
    """An interactive shell on a pseudo-terminal."""

    def __init__(self, argv: list[str], cwd: Path, env: dict[str, str]) -> None:
        self.pid, self.fd = pty.fork()
        if self.pid == 0:  # pragma: no cover - the child
            os.chdir(cwd)
            os.execve(argv[0], argv, env)
        self.seen = ""

    def type(self, text: str, until: str, timeout: float = 20) -> str:
        os.write(self.fd, text.encode())
        end = time.monotonic() + timeout
        start = len(self.seen)
        while re.search(until, self.seen[start:]) is None:
            assert time.monotonic() < end, self.seen[start:]
            if select.select([self.fd], [], [], 0.1)[0]:
                self.seen += os.read(self.fd, 65536).decode(errors="replace")
        return self.seen[start:]

    def close(self) -> None:
        os.kill(self.pid, 9)
        os.waitpid(self.pid, 0)
        os.close(self.fd)


@pytest.mark.parametrize("which", ["bash", "zsh"])
def test_tab_in_a_terminal_completes_and_quotes(
    tmp_path: Path, study: Path, which: str
) -> None:
    for name in HOSTILE[1:]:
        (study / ".awere" / "specs" / f"{name}.json").unlink()
    (study / ".awere" / "specs" / "setup.json").unlink()
    env = environment(tmp_path) | {"PS1": "READY> ", "PROMPT": "READY> "}
    if which == "bash":
        argv = [shell("bash"), "--norc", "--noprofile", "-i"]
        load = f"source {script(tmp_path, 'bash')}\n"
    else:
        argv = [shell("zsh"), "-f", "-i"]
        functions = tmp_path / "functions"
        functions.mkdir()
        script(tmp_path, "zsh").rename(functions / "_awere")
        load = f"fpath=({functions} $fpath); autoload -U compinit; compinit -u\n"
    terminal = Terminal(argv, study, env)
    try:
        terminal.type(load, "READY> ")
        terminal.type("awere li\t", r"list ")
        terminal.type("\x03", "READY> ")
        # The only saved spec is `$(touch pwned)`: Tab inserts it quoted, and
        # awere receives it as one literal name.
        terminal.type("awere show spec \t\n", r"touch pwned[\s\S]*READY> ")
    finally:
        terminal.close()
    assert not (study / "pwned").exists()
