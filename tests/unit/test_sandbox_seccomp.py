"""The seccomp filter of a sandbox (S9 9.4.4), run by a small interpreter of classic
BPF: each answer is the answer the kernel would give to that `seccomp_data`."""

from __future__ import annotations

import errno
import socket
import struct

import pytest

from awere.sandbox import seccomp
from awere.sandbox.seccomp import (
    AUDIT_ARCH_X86_64,
    CLONE,
    CLONE3,
    NUMBERS,
    PRLIMIT64,
    RET_ALLOW,
    RET_ERRNO,
    RET_KILL_PROCESS,
    RLIMIT_CORE,
    SETRLIMIT,
    SOCKET,
    SOCKETPAIR,
    X32_BIT,
)

AUDIT_ARCH_I386 = 0x40000003
AUDIT_ARCH_AARCH64 = 0xC00000B7
AF_VSOCK = 40
AF_PACKET = 17
AF_ALG = 38
AF_TIPC = 30
NETLINK_AUDIT = 9
CLONE_THREAD_FLAGS = 0x3D0F00
READ = 0
EXECVE = 59


def run(
    number: int, arguments: tuple[int, ...] = (), arch: int = AUDIT_ARCH_X86_64
) -> int:
    """The filter's verdict on one call."""
    full = (*arguments, *([0] * (6 - len(arguments))))
    data = struct.pack("<iIQ6Q", number, arch, 0x401000, *full)
    program = seccomp.program()
    accumulator = 0
    counter = 0
    executed = 0
    while True:
        code, jump_true, jump_false, value = struct.unpack_from(
            "<HBBI", program, counter * 8
        )
        counter += 1
        executed += 1
        assert executed < 1000
        if code == 0x20:
            accumulator = struct.unpack_from("<I", data, value)[0]
        elif code == 0x15:
            counter += jump_true if accumulator == value else jump_false
        elif code == 0x45:
            counter += jump_true if accumulator & value else jump_false
        elif code == 0x06:
            return value
        else:
            raise AssertionError(f"instruction {code:#x}")


def errno_answer(number: int) -> int:
    return RET_ERRNO | number


def test_a_foreign_architecture_is_killed_whatever_the_call() -> None:
    assert run(READ, arch=AUDIT_ARCH_I386) == RET_KILL_PROCESS
    assert run(102, arch=AUDIT_ARCH_I386) == RET_KILL_PROCESS  # socketcall
    assert run(READ, arch=AUDIT_ARCH_AARCH64) == RET_KILL_PROCESS


def test_a_number_with_the_x32_bit_is_killed() -> None:
    assert run(X32_BIT | READ) == RET_KILL_PROCESS
    assert run(X32_BIT | SOCKET, (AF_PACKET,)) == RET_KILL_PROCESS


def test_ordinary_calls_pass() -> None:
    assert run(READ) == RET_ALLOW
    assert run(EXECVE) == RET_ALLOW


@pytest.mark.parametrize("name", sorted(NUMBERS))
def test_each_listed_call_answers_eperm(name: str) -> None:
    assert run(NUMBERS[name]) == errno_answer(errno.EPERM)


def test_every_call_the_design_lists_is_in_the_filter() -> None:
    listed = """bpf perf_event_open userfaultfd io_uring_setup io_uring_enter
    io_uring_register keyctl add_key request_key mount umount2 pivot_root unshare setns
    ptrace process_vm_readv process_vm_writev kexec_load kexec_file_load init_module
    finit_module open_by_handle_at""".split()
    assert set(listed) <= set(NUMBERS)


def test_clone3_answers_enosys() -> None:
    assert run(CLONE3) == errno_answer(errno.ENOSYS)


@pytest.mark.parametrize(
    "flag",
    [
        0x00020000,
        0x02000000,
        0x04000000,
        0x08000000,
        0x10000000,
        0x20000000,
        0x40000000,
    ],
)
def test_clone_with_a_namespace_flag_answers_eperm(flag: int) -> None:
    assert run(CLONE, (flag,)) == errno_answer(errno.EPERM)
    assert run(CLONE, (CLONE_THREAD_FLAGS | flag,)) == errno_answer(errno.EPERM)


def test_clone_for_a_thread_or_a_process_passes() -> None:
    assert run(CLONE, (CLONE_THREAD_FLAGS,)) == RET_ALLOW
    assert run(CLONE, (17,)) == RET_ALLOW


RLIMIT_NOFILE = 7
POINTER = 0x7FFE_0000_1000


def test_setrlimit_on_core_answers_eperm_and_on_other_resources_passes() -> None:
    assert run(SETRLIMIT, (RLIMIT_CORE, POINTER)) == errno_answer(errno.EPERM)
    for resource in (0, 3, RLIMIT_NOFILE, 9, 15):
        assert run(SETRLIMIT, (resource, POINTER)) == RET_ALLOW
    assert run(SETRLIMIT, (RLIMIT_CORE | 1 << 32, POINTER)) == errno_answer(errno.EPERM)


def test_prlimit64_on_core_answers_eperm_when_it_sets_a_limit() -> None:
    for pid in (0, 1, 4321):
        assert run(PRLIMIT64, (pid, RLIMIT_CORE, POINTER, 0)) == errno_answer(
            errno.EPERM
        )
        assert run(PRLIMIT64, (pid, RLIMIT_CORE, POINTER, POINTER)) == errno_answer(
            errno.EPERM
        )
    # A pointer whose low word is zero is not null.
    assert run(PRLIMIT64, (0, RLIMIT_CORE, 1 << 32, 0)) == errno_answer(errno.EPERM)


def test_prlimit64_reads_core_and_leaves_other_resources_alone() -> None:
    assert run(PRLIMIT64, (0, RLIMIT_CORE, 0, POINTER)) == RET_ALLOW
    assert run(PRLIMIT64, (0, RLIMIT_CORE, 0, 0)) == RET_ALLOW
    for resource in (0, 3, RLIMIT_NOFILE, 9, 15):
        assert run(PRLIMIT64, (0, resource, POINTER, POINTER)) == RET_ALLOW
        assert run(PRLIMIT64, (0, resource, 0, POINTER)) == RET_ALLOW
    # `RLIMIT_CORE` as the pid or as the new limit is not the resource.
    assert run(PRLIMIT64, (RLIMIT_CORE, RLIMIT_NOFILE, 0, 0)) == RET_ALLOW


def test_a_call_after_the_limit_blocks_still_gets_its_own_verdict() -> None:
    """A block that does not match leaves the call number for the blocks below it."""
    assert run(SETRLIMIT, (RLIMIT_NOFILE, POINTER)) == RET_ALLOW
    assert run(PRLIMIT64, (0, RLIMIT_NOFILE, POINTER, 0)) == RET_ALLOW
    assert run(SOCKET, (AF_PACKET, socket.SOCK_RAW, 0)) == errno_answer(
        errno.EAFNOSUPPORT
    )
    assert run(CLONE, (0x00020000,)) == errno_answer(errno.EPERM)


@pytest.mark.parametrize("call", [SOCKET, SOCKETPAIR])
@pytest.mark.parametrize("family", [socket.AF_UNIX, socket.AF_INET, socket.AF_INET6])
def test_the_allowed_families_pass(call: int, family: int) -> None:
    assert run(call, (family, socket.SOCK_STREAM, 0)) == RET_ALLOW


@pytest.mark.parametrize("call", [SOCKET, SOCKETPAIR])
@pytest.mark.parametrize("family", [AF_VSOCK, AF_PACKET, AF_ALG, AF_TIPC, 0, 3, 45])
def test_every_other_family_answers_eafnosupport(call: int, family: int) -> None:
    assert run(call, (family, socket.SOCK_RAW, 0)) == errno_answer(errno.EAFNOSUPPORT)


def test_netlink_is_the_route_protocol_alone() -> None:
    assert run(SOCKET, (socket.AF_NETLINK, socket.SOCK_RAW, 0)) == RET_ALLOW
    assert run(SOCKET, (socket.AF_NETLINK, socket.SOCK_RAW, NETLINK_AUDIT)) == (
        errno_answer(errno.EAFNOSUPPORT)
    )


def test_the_program_fits_a_filter_and_its_digest_is_stable() -> None:
    assert len(seccomp.program()) % 8 == 0
    assert len(seccomp.program()) // 8 < 4096
    assert seccomp.digest() == seccomp.digest()
    assert seccomp.digest().startswith("sha256:")


def test_a_call_after_a_block_still_sees_its_number() -> None:
    """A block loads an argument into the accumulator only on a path that returns."""
    assert run(CLONE3, (socket.AF_PACKET,)) == errno_answer(errno.ENOSYS)
    assert run(SOCKETPAIR + 1, (0x10000000,)) == RET_ALLOW


def test_syslog_probe_and_filter_are_part_of_the_suite(monkeypatch) -> None:
    from awere.sandbox import probe_program, probes

    observed = []

    def syscall(*arguments):
        observed.append(arguments)
        return -1, errno.EPERM

    suite = probes.suite_digest()
    monkeypatch.setattr(probe_program, "syscall", syscall)
    assert probe_program.ATTEMPTS["syslog"](seccomp.SYSLOG) == (-1, errno.EPERM)
    assert observed == [(seccomp.SYSLOG, 10, 0, 0)]
    assert run(seccomp.SYSLOG) == errno_answer(errno.EOPNOTSUPP)
    monkeypatch.setattr(seccomp, "SYSLOG_ERRNO", errno.EPERM)
    assert probes.suite_digest() != suite
