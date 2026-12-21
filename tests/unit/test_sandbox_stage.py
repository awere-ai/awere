"""The stage (Architecture §7, Sandbox backends and stage), run directly: it needs no sandbox to show what it does."""

from __future__ import annotations

import os
import resource
import shutil
import socket
import struct
import subprocess
import sys
from pathlib import Path

import pytest

from awere.sandbox import frame, seccomp

TOOLS = Path(__file__).resolve().parents[2] / "tools"
COMPILER = frame.PROGRAM.with_name("COMPILER")
SHOW = "/bin/sh"


def stage(
    *arguments: str,
    filter_program: bytes | None = None,
    limits: str = "4:0",
    environment: dict[str, str] | None = None,
    program: Path = frame.PROGRAM,
) -> subprocess.CompletedProcess[str]:
    read, write = os.pipe()
    os.write(write, seccomp.program() if filter_program is None else filter_program)
    os.close(write)
    try:
        return subprocess.run(
            [str(program), str(read), limits, "/tmp", *arguments],
            pass_fds=(read,),
            env=environment if environment is not None else {},
            capture_output=True,
            text=True,
        )
    finally:
        os.close(read)


def shell(
    script: str,
    *variables: str,
    limits: str = "4:0",
    environment: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return stage(
        *variables, "--", SHOW, "-c", script, limits=limits, environment=environment
    )


def test_with_no_arguments_it_ends_with_the_status_of_the_trial() -> None:
    assert subprocess.run([str(frame.PROGRAM)]).returncode == frame.STAGE_TRIAL


def test_the_filter_holds_what_it_runs_and_its_children() -> None:
    result = shell("unshare -U true 2>/dev/null; echo unshare=$?; id -u >/dev/null")
    assert result.returncode == 0, result.stderr
    assert "unshare=0" not in result.stdout


def test_the_filter_is_not_a_descriptor_of_the_program() -> None:
    result = shell("ls /proc/self/fd | wc -l")
    assert result.returncode == 0
    assert int(result.stdout) == 4  # 0, 1, 2 and the listing's own


def test_both_limits_are_set_and_a_limit_never_rises_above_the_hard_one() -> None:
    result = shell(
        "ulimit -Sn; ulimit -Hn; ulimit -Sc; ulimit -Hc", limits="7:1024,4:0"
    )
    assert result.stdout.split() == ["1024", "1024", "0", "0"]
    raised = shell("echo started", limits="7:1024,7:1025")
    assert raised.returncode != 0 and not raised.stdout
    assert "below the planned limit" in raised.stderr


def test_a_core_limit_of_one_is_hard_and_a_component_cannot_raise_it() -> None:
    """The kernel runs no `core_pattern` helper at 1, its guard for a crashing helper."""
    script = (
        "import resource as r, sys\n"
        "print(r.getrlimit(r.RLIMIT_CORE))\n"
        "for limit in ((2, 2), (r.RLIM_INFINITY, r.RLIM_INFINITY), (1, 2)):\n"
        "    try:\n"
        "        r.setrlimit(r.RLIMIT_CORE, limit)\n"
        "        print('raised', limit)\n"
        "    except ValueError as error:\n"
        "        print('refused', error)\n"
        "    except OSError as error:\n"
        "        print('refused', error.errno)\n"
        "print(r.getrlimit(r.RLIMIT_CORE))\n"
    )
    result = stage(
        "--",
        sys.executable,
        "-I",
        "-c",
        script,
        limits=f"{int(resource.RLIMIT_CORE)}:1",
    )
    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    assert lines[0] == lines[-1] == "(1, 1)"
    assert all(line.startswith("refused") for line in lines[1:-1]), lines


def test_the_working_directory_is_the_one_named() -> None:
    assert shell("pwd").stdout.strip() == "/tmp"


def test_the_environment_is_exactly_the_one_given() -> None:
    value = """a,b=c "d" $(id) `id` \\e'"""
    result = shell(
        'printf "%s\\n" "$HOME" "$VALUE"; env | sort',
        "HOME=/awere/work",
        f"VALUE={value}",
        "HOME=/awere/other",
        environment={
            "HOME": "/host/home",
            "KEPT": "yes",
            "PS1": "Apptainer> ",
            "PROMPT_COMMAND": "history -a",
            "TERM": "xterm",
            "APPTAINER_CONTAINER": "/host/root",
            "SINGULARITY_NAME": "root",
        },
    )
    shown = result.stdout.splitlines()
    assert shown[:2] == ["/awere/other", value]
    # What the shell adds of its own (PWD, SHLVL, `_`, OLDPWD) is the program's, not the
    # environment's: nothing of the host's or Apptainer's is there, and a name given
    # twice has its last value.
    names = {line.partition("=")[0] for line in shown[2:]}
    assert {"HOME", "VALUE"} <= names
    assert not names & {
        "KEPT",
        "PS1",
        "PROMPT_COMMAND",
        "TERM",
        "APPTAINER_CONTAINER",
        "SINGULARITY_NAME",
    }


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (("--",), "usage"),
        (("A=1", "/bin/true"), "no program"),
        (("--", "/nowhere/program"), "the program cannot be run"),
    ],
)
def test_a_failure_says_why_and_runs_nothing(
    arguments: tuple[str, ...], message: str
) -> None:
    result = stage(*arguments)
    assert result.returncode == 125
    assert message in result.stderr


@pytest.mark.parametrize(
    ("program", "message"),
    [(b"", "not a program"), (b"123", "not a program"), (b"\0" * 8, "not be loaded")],
)
def test_a_bad_filter_runs_nothing(program: bytes, message: str) -> None:
    result = stage("--", "/bin/true", filter_program=program)
    assert result.returncode == 125
    assert message in result.stderr


def test_a_missing_directory_and_bad_limits_run_nothing() -> None:
    assert shell("true", limits="x").returncode == 125
    assert shell("true", limits="4").returncode == 125
    assert shell("true", limits="99999:1").returncode == 125


PT_DYNAMIC, PT_INTERP, PT_GNU_STACK = 2, 3, 0x6474E551
PF_X, PF_W = 1, 2


def elf_properties(program: Path) -> dict[str, object]:
    """What of an ELF program does not depend on the compiler that built it: it is a
    static x86-64 executable with no loader, no dynamic section, no segment that can be
    written and run, and a stack that cannot run."""
    data = program.read_bytes()
    kind, machine = struct.unpack_from("<HH", data, 16)
    (table,) = struct.unpack_from("<Q", data, 32)
    size, count = struct.unpack_from("<HH", data, 54)
    types: list[int] = []
    flags: dict[int, int] = {}
    for index in range(count):
        p_type, p_flags = struct.unpack_from("<II", data, table + index * size)
        types.append(p_type)
        flags[p_type] = p_flags
    return {
        "class": data[4],
        "kind": kind,
        "machine": machine,
        "interpreter": PT_INTERP in types,
        "dynamic": PT_DYNAMIC in types,
        "writable and executable": any(
            value & PF_X and value & PF_W for value in flags.values()
        ),
        "stack": flags.get(PT_GNU_STACK, 0) & PF_X == 0,
    }


def behavior(program: Path) -> list[tuple[object, ...]]:
    """What a program does in a few runs that touch every step of the stage."""
    runs: list[tuple[object, ...]] = []
    done = subprocess.run([str(program)], capture_output=True, text=True)
    runs.append((done.returncode, done.stdout, done.stderr))
    for arguments, limits, filter_program in (
        (("--",), "4:0", None),
        (("--", "/nowhere/program"), "4:0", None),
        (("--", SHOW, "-c", "env | sort; ls /proc/self/fd | wc -l"), "4:0", None),
        (("A=1", "B=2", "A=3", "--", SHOW, "-c", "env | sort"), "4:0", None),
        (("--", SHOW, "-c", "ulimit -Hn; ulimit -Hc"), "7:1024,4:0", None),
        (("--", SHOW, "-c", "unshare -U true; echo $?"), "4:0", None),
        (("--", SHOW), "4:0", b"123"),
        (("--", SHOW), "x", None),
    ):
        done = stage(
            *arguments, limits=limits, filter_program=filter_program, program=program
        )
        runs.append((done.returncode, done.stdout, done.stderr))
    return runs


def compare_with_a_build(tmp_path: Path, built_with: str) -> None:
    """With the compiler that built the shipped program, byte for byte. With another
    one, the bytes differ, and what does not depend on the compiler is compared: the
    kind of program and what it does."""
    if shutil.which("gcc") is None:
        pytest.skip("no compiler here")
    target = tmp_path / "stage"
    subprocess.run([str(TOOLS / "build_stage.sh"), str(target)], check=True)
    shown = subprocess.run(
        ["gcc", "--version"], capture_output=True, text=True
    ).stdout.splitlines()[0]
    if shown == built_with:
        assert target.read_bytes() == frame.program_bytes()
        return
    assert elf_properties(target) == elf_properties(frame.PROGRAM)
    assert elf_properties(target)["interpreter"] is False
    assert behavior(target) == behavior(frame.PROGRAM)


def test_the_shipped_program_is_built_from_the_source(tmp_path: Path) -> None:
    compare_with_a_build(tmp_path, COMPILER.read_text().strip())


def test_a_build_by_another_compiler_is_compared_by_what_can_be_compared(
    tmp_path: Path,
) -> None:
    """The branch for a machine whose compiler is not the one named in `COMPILER`."""
    compare_with_a_build(tmp_path, "gcc (another) 1.0")


def test_the_comparison_of_two_builds_sees_a_program_that_differs(
    tmp_path: Path,
) -> None:
    """The check for another compiler is worth what it can tell apart."""
    other = tmp_path / "stage"
    other.write_bytes(Path("/bin/true").read_bytes())
    other.chmod(0o755)
    assert elf_properties(other) != elf_properties(frame.PROGRAM)
    assert behavior(other) != behavior(frame.PROGRAM)


def test_the_frame_holds_the_stage_and_the_empty_places(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AWERE_IMAGE_STORE", str(tmp_path / "cache" / "images"))
    made = frame.frame()
    assert made == frame.frame()
    assert Path(made.awere, "stage").read_bytes() == frame.program_bytes()
    assert os.access(Path(made.awere, "stage"), os.X_OK)
    assert sorted(os.listdir(made.awere)) == ["code", "run", "stage", "work"]
    assert os.listdir(made.empty) == []
    assert Path(made.nofile).stat().st_size == 0
    assert sorted(os.listdir(made.trial)) == ["awere", "dev", "proc", "sys", "tmp"]


def _free_port() -> int:
    with socket.create_server(("127.0.0.1", 0)) as probe:
        return probe.getsockname()[1]


def test_listen_hands_over_one_listener_per_port_and_closes_its_socket() -> None:
    """Architecture §7, Sandbox backends and stage. Bound on 127.0.0.1, listening, in order, and nothing reaches the program."""
    ports = [_free_port(), _free_port()]
    outer, inner = socket.socketpair()
    with outer, inner:
        result = subprocess.Popen(
            [str(frame.PROGRAM), "listen", str(inner.fileno()), ",".join(map(str, ports)),
             "--", SHOW, "-c", "ls /proc/self/fd"],
            pass_fds=(inner.fileno(),), stdout=subprocess.PIPE, text=True, env={},
        )  # fmt: skip
        inner.close()
        received = []
        while True:
            data, numbers, _, _ = socket.recv_fds(outer, 1, 2)
            if not data:
                break
            assert data == b"L" and len(numbers) == 1
            received.append(socket.socket(fileno=numbers[0]))
        shown, _ = result.communicate(timeout=30)
    assert result.returncode == 0
    assert [sock.getsockname() for sock in received] == [
        ("127.0.0.1", p) for p in ports
    ]
    assert all(
        sock.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN) for sock in received
    )
    assert set(shown.split()) - {"0", "1", "2"} <= {"3"}  # `ls` itself
    for sock in received:
        sock.close()


@pytest.mark.parametrize("ports", ["0", "70000", "18080;1", ""])
def test_listen_refuses_what_is_no_port(ports: str) -> None:
    outer, inner = socket.socketpair()
    with outer, inner:
        result = subprocess.run(
            [str(frame.PROGRAM), "listen", str(inner.fileno()), ports, "--", SHOW, "-c", "true"],
            pass_fds=(inner.fileno(),), capture_output=True, text=True, env={},
        )  # fmt: skip
    expected = 0 if ports == "" else 125
    assert result.returncode == expected, result.stderr


def test_listen_without_its_socket_fails() -> None:
    result = subprocess.run(
        [str(frame.PROGRAM), "listen", "99", str(_free_port()), "--", SHOW, "-c", "true"],
        capture_output=True, text=True, env={},
    )  # fmt: skip
    assert result.returncode == 125 and "handed over" in result.stderr
