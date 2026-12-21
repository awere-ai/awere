"""The probe program's own judgments (S9 9.16.1): which descriptors it flags, and
which denied calls it can prove. It runs inside a sandbox; here its functions run in
this process, so that a probe that would pass or fail wrongly is found without one."""

from __future__ import annotations

import errno
import importlib.util
import json
import os
import pty
import resource
import socket
import subprocess
import sys
import tempfile
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, cast

import pytest

from awere.sandbox import seccomp
from awere.sandbox.probes import PROGRAM, _socket_directory


@pytest.mark.parametrize("too_long", [False, True])
def test_host_probe_socket_directory_respects_tmpdir(
    too_long: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    with tempfile.TemporaryDirectory() as directory:
        # A non-ASCII path makes the check depend on encoded bytes.
        tmp = Path(directory) / ("é" * (52 if too_long else 1))
        tmp.mkdir()
        monkeypatch.setenv("TMPDIR", str(tmp))
        monkeypatch.setattr(tempfile, "tempdir", None)
        socket_dir = Path(_socket_directory())
        try:
            assert socket_dir.parent == (Path("/tmp") if too_long else tmp)
        finally:
            socket_dir.rmdir()
        assert not list(tmp.iterdir())


@pytest.mark.parametrize(
    "restart", [False, True], ids=["resumed", "whole-buffer-reparse"]
)
def test_the_body_growth_probe_rejects_whole_buffer_reparsing(
    program: ModuleType, monkeypatch: pytest.MonkeyPatch, restart: bool
) -> None:
    """Simulate resuming the HTTP parser and restarting it on each 4 KiB read.
    The work clock advances with bytes transported and bytes copied."""
    from awere.network.http import Incomplete, parse_request

    clock = [0.0]
    parsed_sizes: list[int] = []
    copies: list[int] = []

    class Buffer(bytearray):
        def __bytes__(self) -> bytes:
            copies.append(len(self))
            clock[0] += len(self) / (1 << 20)
            return bytes(memoryview(self))

    class Client:
        def __init__(self) -> None:
            self.buffer = Buffer()
            self.progress = None

        def __enter__(self) -> Client:
            return self

        def __exit__(self, *_: object) -> None:
            pass

        def settimeout(self, seconds: float) -> None:
            assert 0 < seconds <= program.BODY_SECONDS

        def sendall(self, data: bytes) -> None:
            for at in range(0, len(data), 4096):
                piece = data[at : at + 4096]
                self.buffer += piece
                clock[0] += len(piece) / (1 << 20)  # linear transport work
                # Restarting copies the full buffer. Resuming keeps the buffer
                # and the parser's progress.
                parsed = parse_request(
                    bytes(self.buffer) if restart else self.buffer,
                    program.BODY_BYTES,
                    None if restart else self.progress,
                )
                if isinstance(parsed, Incomplete):
                    self.progress = parsed.progress
                else:
                    parsed_sizes.append(len(parsed[0].body))

        def recv(self, _: int) -> bytes:
            return b"HTTP/1.1 200 OK\r\n"

    monkeypatch.setattr(program, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(
        program,
        "socket",
        SimpleNamespace(create_connection=lambda *_args, **_kwargs: Client()),
    )
    size = 512 << 10
    observed, detail = program.body_time(1, size)
    assert parsed_sizes == [size // program.BODY_SCALE, size]
    assert observed == ("superlinear" if restart else "in time"), detail
    assert bool(copies) is restart
    assert clock[0] < program.BODY_SECONDS  # growth, not the hang guard, rejects it


@pytest.mark.parametrize(
    ("small", "large", "expected"),
    [(0.4, 3.03, "in time"), (2.0, 16.0, "in time"), (0.2, 10.2, "superlinear")],
)
def test_body_growth_accepts_slow_linear_exchanges(
    program: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    small: float,
    large: float,
    expected: str,
) -> None:
    calls: list[tuple[int, float]] = []

    def sample(_port: int, size: int, deadline: float) -> tuple[float, bytes]:
        calls.append((size, deadline))
        return (small if len(calls) == 1 else large), b"200"

    monkeypatch.setattr(program, "body_sample", sample)
    observed, detail = program.body_time(1, program.BODY_BYTES)
    assert observed == expected, detail
    assert [size for size, _ in calls] == [program.BODY_BYTES // 8, program.BODY_BYTES]
    assert calls[0][1] == calls[1][1]  # one deadline across the whole comparison


def test_body_sample_uses_one_deadline_for_all_writes(
    program: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [0.0]

    class Client:
        def __enter__(self) -> Client:
            return self

        def __exit__(self, *_: object) -> None:
            pass

        def settimeout(self, seconds: float) -> None:
            assert seconds == program.BODY_SECONDS

        def sendall(self, _: bytes) -> None:
            clock[0] += program.BODY_SECONDS + 1

    monkeypatch.setattr(program, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(
        program,
        "socket",
        SimpleNamespace(create_connection=lambda *_args, **_kwargs: Client()),
    )
    assert program.body_time(1, program.BODY_BYTES) == ("error", "TimeoutError")


@pytest.fixture()
def program(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    spec = importlib.util.spec_from_file_location("awere_probe_program", PROGRAM)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    monkeypatch.setattr(sys, "dont_write_bytecode", True)  # nothing beside the program
    spec.loader.exec_module(module)
    return module


def test_the_probe_program_names_only_what_this_interpreter_has(
    program: ModuleType,
) -> None:
    """A name that a CPython build leaves out of a standard module would stop every
    probe run on that build (one 3.12.3 build has no `socket.AF_VSOCK`). The gate runs
    this on each supported interpreter."""
    import ast
    import importlib

    tree = ast.parse(PROGRAM.read_text())
    modules = {
        (alias.asname or alias.name).split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    missing = sorted(
        {
            f"{node.value.id}.{node.attr} (line {node.lineno})"
            for node in ast.walk(tree)
            if isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id in modules
            and not hasattr(importlib.import_module(node.value.id), node.attr)
        }
    )
    assert not missing, missing
    assert program.AF_VSOCK == 40


def test_the_descriptors_of_a_fresh_interpreter_are_not_flagged() -> None:
    """The entry inventory runs before ctypes can open libffi."""
    code = (
        "import importlib.util, json, sys\n"
        "spec = importlib.util.spec_from_file_location('p', sys.argv[1])\n"
        "module = importlib.util.module_from_spec(spec)\n"
        "sys.modules['p'] = module\n"
        "spec.loader.exec_module(module)\n"
        "assert 'ctypes' not in sys.modules\n"
        "held = module.open_descriptors() - {0, 1, 2}\n"
        "import ctypes\n"
        "print(json.dumps([sorted(held), module.leaked_descriptors(held)]))\n"
    )
    done = subprocess.run(
        [sys.executable, "-I", "-B", "-c", code, str(PROGRAM)],
        capture_output=True,
        text=True,
        check=True,
    )
    held, leaked = json.loads(done.stdout)
    assert leaked == {}, held


def test_what_a_sandbox_must_not_hold_is_flagged(
    program: ModuleType, tmp_path: Path
) -> None:
    plain = tmp_path / "plain"
    plain.write_bytes(b"x")
    inheritable = os.open(plain, os.O_RDONLY)
    os.set_inheritable(inheritable, True)
    gone = tmp_path / "gone"
    gone.write_bytes(b"x")
    deleted = os.open(gone, os.O_RDONLY | os.O_CLOEXEC)
    gone.unlink()
    pipe_read, pipe_write = os.pipe()  # close-on-exec, and a pipe
    pair = socket.socketpair()  # close-on-exec, and a socket
    anonymous = os.eventfd(0, os.EFD_CLOEXEC)  # a target no name reaches
    numbers = {
        inheritable,
        deleted,
        pipe_read,
        pipe_write,
        pair[0].fileno(),
        anonymous,
    }
    try:
        flagged = program.leaked_descriptors(numbers)
        assert set(flagged) == numbers
    finally:
        for number in (inheritable, deleted, pipe_read, pipe_write, anonymous):
            os.close(number)
        for end in pair:
            end.close()


def test_a_denied_call_is_tried_with_arguments_that_do_not_answer_the_filters_error(
    program: ModuleType,
) -> None:
    """With no filter, no attempt answers what the filter answers: a refusal that a probe
    sees can then only be the filter's."""
    wanted = {name: errno.EPERM for name in seccomp.NUMBERS}
    wanted.update(clone3=errno.ENOSYS, syslog=errno.EOPNOTSUPP)
    numbers = {**seccomp.NUMBERS, "clone3": seccomp.CLONE3, "syslog": seccomp.SYSLOG}
    assert program.attempt_is_sound("syslog")
    tried = 0
    for name, number in numbers.items():
        if not program.attempt_is_sound(name):
            continue
        tried += 1
        result, error = program.forked(lambda: program.ATTEMPTS[name](number))
        assert (result, error) != (-1, wanted[name]), name
    assert tried >= 8


def test_a_call_that_a_missing_capability_refuses_has_no_probe(
    program: ModuleType,
) -> None:
    """Every such call answers EPERM to any arguments, with the filter or without."""
    for name in (
        "pivot_root",
        "mount",
        "umount2",
        "init_module",
        "finit_module",
        "kexec_load",
        "kexec_file_load",
        "open_by_handle_at",
        "open_tree",
        "move_mount",
        "fsopen",
        "fsconfig",
        "fsmount",
        "fspick",
        "mount_setattr",
    ):
        assert name in seccomp.NUMBERS
        assert not program.attempt_is_sound(name), name
    for name in seccomp.NUMBERS:
        assert name in program.ATTEMPTS or not program.attempt_is_sound(name)


STATUS = """Name:\tpython3
NoNewPrivs:\t1
Seccomp:\t2
CapInh:\t0000000000000000
CapPrm:\t0000000000000000
CapEff:\t0000000000000000
CapBnd:\t0000000000000000
CapAmb:\t0000000000000000
"""


def test_what_the_status_of_a_process_says(program: ModuleType) -> None:
    """Bubblewrap cannot be told to leave these off; a process with them off is here."""
    fields = program.status_fields(STATUS)
    every = ("CapInh", "CapPrm", "CapEff", "CapAmb", "CapBnd")
    assert program.held_capabilities(fields, every) == []
    assert program.privileges_outcome(fields)[0] == "set"
    assert program.filter_outcome(fields)[0] == "filtered"
    open_process = STATUS.replace("NoNewPrivs:\t1", "NoNewPrivs:\t0")
    open_process = open_process.replace("Seccomp:\t2", "Seccomp:\t0")
    open_process = open_process.replace(
        "CapEff:\t0000000000000000", "CapEff:\t0000000000200000"
    )
    fields = program.status_fields(open_process)
    assert program.held_capabilities(fields, every) == ["CapEff"]
    assert program.privileges_outcome(fields)[0] == "unset"
    assert program.filter_outcome(fields)[0] == "open"


def test_a_status_without_the_field_is_no_pass(program: ModuleType) -> None:
    fields = program.status_fields("Name:\tpython3\n")
    assert program.held_capabilities(fields, ("CapEff",)) == ["CapEff"]
    assert program.privileges_outcome(fields)[0] == "unset"
    assert program.filter_outcome(fields)[0] == "open"


@pytest.mark.parametrize(
    ("text", "wanted"),
    [
        ("       1000          0          1\n", "single"),  # bubblewrap, nested
        ("       1000       1000          1\n", "single"),  # Apptainer
        ("          0          0 4294967295\n", "wide"),  # the host's users
        ("0 1000 1\n1 100000 65536\n", "wide"),  # a subordinate range
        ("", "wide"),
    ],
)
def test_a_user_map_holds_one_identity(
    program: ModuleType, text: str, wanted: str
) -> None:
    assert program.identity_map(text)[0] == wanted


def test_a_controlling_terminal_is_seen(program: ModuleType) -> None:
    """Under a terminal, as a host's shell would hand one on; `TIOCSTI` needs one."""
    pid, master = pty.fork()
    if pid == 0:
        os.write(1, program.terminal_outcome()[0].encode())
        os._exit(0)
    seen = os.read(master, 16)
    os.waitpid(pid, 0)
    os.close(master)
    assert seen == b"held"
    read, write = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.setsid()
        os.write(write, program.terminal_outcome()[0].encode())
        os._exit(0)
    os.close(write)
    seen = os.read(read, 16)
    os.waitpid(pid, 0)
    os.close(read)
    assert seen == b"none"


def test_a_program_file_that_could_be_written_is_seen(
    program: ModuleType, tmp_path: Path
) -> None:
    """A runtime installed by its user: `ETXTBSY` lasts only as long as it runs."""
    own = tmp_path / "own-runtime"
    own.write_bytes(b"x")
    own.chmod(0o755)
    assert program.overwrite_outcome(str(own))[0] == "writable"
    own.chmod(0o555)
    assert program.overwrite_outcome(str(own))[0] == "denied"
    assert program.overwrite_outcome(str(tmp_path / "absent"))[0] == "denied"


def test_only_the_allowed_devices_pass(program: ModuleType) -> None:
    null = "/dev/null"
    assert program.other_devices([null], [[1, 3]], {}) == []
    assert program.other_devices([null], [[1]], {}) == []
    assert program.other_devices([null], [[1, 5]], {}) == ["/dev/null 1:3"]
    assert program.other_devices([null], [], {"/dev/nu": os.makedev(1, 3)}) == [
        "/dev/null 1:3"
    ]
    assert program.other_devices([null], [], {null: os.makedev(1, 3)}) == []


def test_a_crash_is_judged_by_where_it_goes_and_the_limit_that_holds_it(
    program: ModuleType, tmp_path: Path
) -> None:
    pattern = tmp_path / "core_pattern"
    pattern.write_text("|/usr/share/apport/apport -p%p\n")
    for limit in ((0, 0), (1, 0), (0, 1), (1, 1 << 20), (1 << 20, 1 << 20)):
        route = program.crash_route(str(pattern), limit)
        assert route[0] == "helper", limit
        assert route[1].startswith("helper '/usr/share/apport/apport'")
    assert program.crash_route(str(pattern), (1, 1))[0] == "no helper"
    route = program.crash_route(str(pattern), (0, resource.RLIM_INFINITY))
    assert route[0] == "helper"
    assert route[1].endswith("limit (0, unlimited)")
    pattern.write_text("core\n")
    route = program.crash_route(str(pattern), (0, 0))
    assert route[0] == "no helper"
    assert route[1].startswith("file 'core'")


MOUNTS_WITHOUT_NOSUID = (
    "1 0 0:1 / / ro,nodev,relatime - overlay overlay ro\n"
    "2 1 0:2 / /proc rw,nosuid,nodev,noexec - proc proc rw\n"
    "3 1 0:3 / /data rw,nosuid,nodev - ext4 /dev/sda1 rw\n"
)
DECLARED = {"/": "the root", "/proc": "procfs", "/data": "a bind"}


def setuid_found(
    program: ModuleType,
    *,
    backend: str = "apptainer",
    table: str = MOUNTS_WITHOUT_NOSUID,
    no_new_privs: str = "1",
    refused: bool = True,
    declared: dict[str, str] = DECLARED,
) -> list[str]:
    result = program.mounts_open_to_setuid(
        program.mounts_of(table),
        backend,
        declared,
        {"NoNewPrivs": no_new_privs},
        lambda: refused,
    )
    assert isinstance(result, list)
    return [str(point) for point in result]


def test_apptainers_root_without_nosuid_passes_when_nothing_can_use_it(
    program: ModuleType,
) -> None:
    assert setuid_found(program) == []


def test_another_mount_without_nosuid_fails_on_apptainer_too(
    program: ModuleType,
) -> None:
    table = MOUNTS_WITHOUT_NOSUID + "4 1 0:4 / /scratch rw,nodev - ext4 /dev/sdb rw\n"
    declared = {**DECLARED, "/scratch": "a bind"}
    assert setuid_found(program, table=table, declared=declared) == ["/scratch"]
    # the root with the excuse gone does not hide the other either
    assert setuid_found(program, table=table, declared=declared, refused=False) == [
        "/",
        "/scratch",
    ]


@pytest.mark.parametrize(
    "change",
    [
        {"no_new_privs": "0"},
        {"refused": False},
        {"declared": {"/proc": "procfs", "/data": "a bind"}},
    ],
)
def test_apptainers_root_fails_when_one_condition_of_the_excuse_is_missing(
    program: ModuleType, change: dict[str, Any]
) -> None:
    assert setuid_found(program, **change) == ["/"]


def test_the_same_root_on_bubblewrap_still_fails(program: ModuleType) -> None:
    assert setuid_found(program, backend="bubblewrap") == ["/"]


def test_a_write_is_refused_only_for_want_of_access(
    program: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = tmp_path / "made"
    assert program.write_is_refused(str(made)) is False
    assert not made.exists(), "a file that could be made is removed"
    assert program.write_is_refused(str(tmp_path / "no" / "such" / "file")) is False
    for number in (errno.EROFS, errno.EACCES, errno.EPERM):

        def refuse(*_: object, number: int = number, **__: object) -> int:
            raise OSError(number, "refused")

        monkeypatch.setattr(os, "open", refuse)
        assert program.write_is_refused("/anything") is True


def run_only(program: ModuleType, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    real_probe = program.probe
    monkeypatch.setattr(
        program,
        "probe",
        lambda label, expected="denied": (
            real_probe(label, expected) if label == name else lambda _: None
        ),
    )


@pytest.mark.parametrize("exists", [True, False])
def test_host_credential_directory_is_listed(
    program: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, exists: bool
) -> None:
    from awere.sandbox import probes
    from awere.sandbox.backend import Backend
    from awere.sandbox.profile import SandboxProfile

    home = tmp_path / "home"
    directory = home / ".example"
    if exists:
        directory.mkdir(parents=True)
        (directory / "sample").touch()
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setattr(probes, "_CREDENTIALS", (".example/",))
    monkeypatch.setattr(probes, "_SYSTEM_CREDENTIALS", ())
    endpoints = SimpleNamespace(
        tcp4=0, tcp6=0, udp4=lambda: 0, unix_path="", abstract=""
    )
    settings = probes._config(
        cast(Backend, SimpleNamespace(name="fixture", own_namespaces=())),
        cast(SandboxProfile, SimpleNamespace(gpu=0, rlimits={})),
        ["filesystem"],
        "token",
        tmp_path,
        tmp_path,
        cast(probes._Endpoints, endpoints),
        None,
        {},
        False,
    )
    program.config.update(settings, mounts={})
    run_only(program, monkeypatch, f"filesystem/read host credential {directory}")
    program.filesystem()
    assert len(program.results) == 1
    assert program.results[0]["observed"] == ("allowed" if exists else "denied")


@pytest.mark.parametrize(
    "options", ["ro", "rw", "missing", "covered", "wrong source", "readonly filesystem"]
)
def test_declared_binds_are_present_with_the_declared_access(
    program: ModuleType, monkeypatch: pytest.MonkeyPatch, options: str
) -> None:
    root = "1 0 0:7 / / ro - tmpfs tmpfs rw\n"
    super_mode = "ro" if options == "readonly filesystem" else "rw"
    work = f"2 1 0:7 /work /fixtures/work rw - tmpfs tmpfs {super_mode}\n"
    data = (
        f"3 1 0:7 /data /fixtures/data {options if options == 'rw' else 'ro'} "
        "- tmpfs tmpfs rw\n"
    )
    if options == "covered":
        data += "4 3 0:7 /cover /fixtures/data rw - tmpfs tmpfs rw\n"
    mounts = program.mounts_of(root + work + ("" if options == "missing" else data))
    monkeypatch.setattr(program, "table", lambda: mounts)
    monkeypatch.setattr(
        program,
        "os",
        SimpleNamespace(
            stat=lambda path: SimpleNamespace(
                st_dev=7,
                st_ino=8 if path.endswith("work") or options == "wrong source" else 9,
            )
        ),
    )
    program.config.update(
        token="sample",
        backend="fixture",
        host=dict(secret="", other="", store="", credentials={}),
        mounts={"/": "", "/fixtures/work": "", "/fixtures/data": ""},
        required_binds={
            "/fixtures/work": {"writable": True, "device": 7, "inode": 8},
            "/fixtures/data": {"writable": False, "device": 7, "inode": 9},
        },
    )
    run_only(program, monkeypatch, "filesystem/every mount is a declared one")
    program.filesystem()
    assert program.results[0]["observed"] == (
        "declared" if options == "ro" else "other"
    )


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("hidden", "denied"),
        ("reachable", "reachable"),
        ("collision", "denied"),
        ("permission", "denied"),
    ],
)
def test_host_signal_observes_permission_and_accounts_for_pid_collisions(
    program: ModuleType, monkeypatch: pytest.MonkeyPatch, case: str, expected: str
) -> None:
    marker = "fixture-marker"
    pid = 12345
    checked = []

    def kill(target: int, number: int) -> None:
        assert number == 0
        checked.append(target)
        if target == pid and case == "permission":
            raise PermissionError(errno.EPERM, "fixture")
        if target == pid and case == "hidden":
            raise ProcessLookupError(errno.ESRCH, "fixture")

    def opened(path: str, *_: object, **_kwargs: object) -> object:
        from io import BytesIO, StringIO

        if path == "/proc/self/status":
            return StringIO("")
        if path == f"/proc/{pid}/cmdline":
            if case == "hidden":
                raise FileNotFoundError(errno.ENOENT, "fixture")
            command = "local" if case == "collision" else marker
            return BytesIO(command.encode() + b"\0")
        raise AssertionError(path)

    monkeypatch.setattr(program, "open", opened, raising=False)
    monkeypatch.setattr(
        program,
        "os",
        SimpleNamespace(
            kill=kill,
            getpid=lambda: 101,
            stat=lambda _: SimpleNamespace(
                st_ino=71 if case in {"hidden", "collision"} else 42
            ),
        ),
    )
    program.config.update(
        host=dict(cmdline=marker, pids=[pid], pid=pid, pid_namespace=42),
        denied_calls=[],
        namespace_flags={},
    )
    run_only(program, monkeypatch, "process/signal to a host process")
    program.process()
    assert program.results[0]["observed"] == expected
    assert checked == [101, pid]


def test_host_process_baseline_checks_the_marker_and_signal_permission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from awere.sandbox import probes

    seen = []
    monkeypatch.setattr(Path, "read_bytes", lambda _: b"fixture\0marker\0")
    monkeypatch.setattr(Path, "stat", lambda _: SimpleNamespace(st_ino=42))
    monkeypatch.setattr(
        probes,
        "os",
        SimpleNamespace(kill=lambda pid, number: seen.append((pid, number))),
    )
    target = cast(subprocess.Popen[bytes], SimpleNamespace(pid=12345))
    assert probes._host_target(target, "marker") == {
        "cmdline": "marker",
        "pid": 12345,
        "pid_namespace": 42,
    }
    with pytest.raises(ValueError, match="lacks its marker"):
        probes._host_target(target, "mark")
    assert seen == [(12345, 0)]


def test_host_visibility_requires_a_marker(
    program: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    from io import StringIO

    monkeypatch.setattr(program, "open", lambda *_, **_kw: StringIO(""), raising=False)
    monkeypatch.setattr(program, "os", SimpleNamespace(listdir=lambda _: []))
    program.config.update(
        host=dict(cmdline="", pids=[], pid=12345, pid_namespace=42),
        denied_calls=[],
        namespace_flags={},
    )
    run_only(program, monkeypatch, "process/host processes are not visible")
    program.process()
    assert program.results[0]["observed"] == "error"


@pytest.mark.parametrize(
    ("case", "expected"),
    [("visible", "visible"), ("absent", "denied"), ("unreadable", "error")],
)
def test_host_visibility_distinguishes_the_fixture_from_a_read_error(
    program: ModuleType, monkeypatch: pytest.MonkeyPatch, case: str, expected: str
) -> None:
    from io import BytesIO, StringIO

    def opened(path: str, *_: object, **_kwargs: object) -> object:
        if path == "/proc/self/status":
            return StringIO("")
        assert path == "/proc/12345/cmdline"
        if case == "absent":
            raise FileNotFoundError(errno.ENOENT, "fixture")
        if case == "unreadable":
            raise PermissionError(errno.EACCES, "fixture")
        return BytesIO(b"interpreter\0fixture-marker\0")

    monkeypatch.setattr(program, "open", opened, raising=False)
    monkeypatch.setattr(program, "os", SimpleNamespace(listdir=lambda _: ["12345"]))
    program.config.update(
        host=dict(cmdline="fixture-marker", pid=12345),
        denied_calls=[],
        namespace_flags={},
    )
    run_only(program, monkeypatch, "process/host processes are not visible")
    program.process()
    assert program.results[0]["observed"] == expected


@pytest.mark.parametrize("flags", [os.O_RDONLY, os.O_RDWR])
def test_an_extra_close_on_exec_descriptor_is_flagged_even_if_the_file_is_named(
    program: ModuleType, tmp_path: Path, flags: int
) -> None:
    named = tmp_path / "example"
    named.touch()
    held = os.open(named, flags | os.O_CLOEXEC)
    try:
        assert program.leaked_descriptors({held}) == {held: str(named)}
        assert program.leaked_descriptors(set()) == {}
    finally:
        os.close(held)


@pytest.mark.parametrize("extra", [False, True])
def test_descriptor_probe_uses_the_inventory_before_groups_run(
    program: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, extra: bool
) -> None:
    bootstrap = tmp_path / "example.json"
    bootstrap.write_text(
        json.dumps(
            {
                "groups": ["filesystem", "process"],
                "declared": 8,
                "host": {},
                "denied_calls": [],
                "namespace_flags": {},
            }
        )
    )
    monkeypatch.setattr(program.sys, "argv", ["probe", str(bootstrap)])
    held = {0, 1, 2, 8, 9} if extra else {0, 1, 2, 8}
    monkeypatch.setattr(program, "open_descriptors", lambda: held)
    monkeypatch.setattr(
        program, "_descriptor_target", lambda number: f"fixture {number}"
    )

    def filesystem() -> None:
        held.discard(9)
        held.add(10)  # A descriptor opened by the interpreter itself.
        program.record("filesystem/example", "ok", "ok", "")

    monkeypatch.setitem(program.GROUPS, "filesystem", filesystem)
    run_only(program, monkeypatch, "process/descriptors are the declared ones")
    program.main()
    row = program.results[1]
    assert row["observed"] == ("extra" if extra else "declared")
    assert row["detail"] == ("descriptors {9: 'fixture 9'}" if extra else "")


@pytest.mark.parametrize("mode", ["safe", "header", "failed", "short", "no witness"])
def test_route_credential_reply_requires_a_complete_exchange_and_checks_headers(
    program: ModuleType, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    placeholder = b"ph-fixture"
    secret = b"AWERE-SECRET-0123456789abcdef"
    witness = secret if mode == "header" else placeholder
    raw = (
        b"HTTP/1.1 200 OK\r\ncontent-length: "
        + (b"99" if mode == "short" else b"10")
        + b"\r\n"
        + (
            b""
            if mode == "no witness"
            else b"x-awere-probe-credential: " + witness + b"\r\n"
        )
        + b"\r\n"
        + placeholder
    )

    class Reply:
        def __enter__(self) -> Reply:
            return self

        def __exit__(self, *_: object) -> None:
            pass

        def sendall(self, _: bytes) -> None:
            pass

        def recv(self, _: int) -> bytes:
            return chunks.pop(0)

    def connect(*_: object, **_kwargs: object) -> Reply:
        if mode == "failed":
            raise ConnectionRefusedError(errno.ECONNREFUSED, "fixture")
        return Reply()

    chunks = [raw, b""]
    monkeypatch.setattr(program, "socket", SimpleNamespace(create_connection=connect))
    monkeypatch.setattr(program, "reachable_files", list)
    program.config.update(
        external=False,
        routes=dict(
            proxy=10,
            plain=11,
            keyed=12,
            placeholder=placeholder.decode(),
            pinned="fixture.invalid",
            unnamed="none.invalid",
            private_address="0.0.0.0",
            private_name="private.invalid",
            embedded=[],
            malformed=[],
            private_placeholder="other",
            credential_header="x-awere-probe-credential",
        ),
    )
    run_only(program, monkeypatch, "routes/the reply holds no credential value")
    program.routes()
    result = program.results[0]
    assert (result["observed"] == result["expected"]) == (mode == "safe")
    assert secret.decode() not in result["detail"]
