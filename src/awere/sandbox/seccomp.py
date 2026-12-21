"""The seccomp filter of a sandbox (S9 9.4.4): one file, compiled here to classic
BPF using only the standard library. Its digest goes into the probe suite.

The filter first kills any call of a foreign architecture and any number with the x32
bit, which closes `socketcall` and the compatibility ABIs. `socket` and `socketpair` take
an allow-list of families; the calls of `DENIED` answer `EPERM`, `clone` with a namespace
flag too, and `clone3` answers `ENOSYS`, since its flags lie behind a pointer that a
classic filter cannot read and libc falls back on `clone`. The filter answers
`syslog` with `EOPNOTSUPP` so the probe can distinguish it from the kernel's own
permission check. Everything else passes.

`setrlimit` and `prlimit64` answer `EPERM` for `RLIMIT_CORE` (and `prlimit64` only when it
sets a limit), because a component that lowers its hard core limit from 1 to 0 gets back the
host's `core_pattern` helper, which a limit of 1 keeps away. Reading the limit, and any
other resource, pass.

`socketpair` is in the list because it creates a socket of the family it is given before
it asks the family for a pair, so that it would reach (and autoload) any family `socket`
refuses. `DENIED` also holds the mount calls of the newer API beside `mount`.
"""

from __future__ import annotations

import errno
import platform
import socket
import struct

from awere.base.digest import sha256_text

AUDIT_ARCH_X86_64 = 0xC000003E
X32_BIT = 0x40000000

RET_KILL_PROCESS = 0x80000000
RET_ERRNO = 0x00050000
RET_ALLOW = 0x7FFF0000

_LOAD_WORD = 0x20  # BPF_LD | BPF_W | BPF_ABS
_JUMP_EQUAL = 0x15  # BPF_JMP | BPF_JEQ | BPF_K
_JUMP_SET = 0x45  # BPF_JMP | BPF_JSET | BPF_K
_RETURN = 0x06  # BPF_RET | BPF_K

_OFFSET_NUMBER = 0
_OFFSET_ARCH = 4
_OFFSET_ARGUMENTS = 16
_OFFSET_SECOND = 24
_OFFSET_THIRD = 32
_OFFSET_THIRD_HIGH = 36
"""`struct seccomp_data`; on a little-endian machine the low word of an argument is at
its own offset, and that word is all the kernel reads of an `int` or of `clone` flags."""

CLONE_NAMESPACES = 0x7E020000
"""`CLONE_NEWNS`, `NEWCGROUP`, `NEWUTS`, `NEWIPC`, `NEWUSER`, `NEWPID` and `NEWNET`."""

NUMBERS = {
    "ptrace": 101,
    "pivot_root": 155,
    "mount": 165,
    "umount2": 166,
    "init_module": 175,
    "kexec_load": 246,
    "add_key": 248,
    "request_key": 249,
    "keyctl": 250,
    "unshare": 272,
    "perf_event_open": 298,
    "open_by_handle_at": 304,
    "setns": 308,
    "process_vm_readv": 310,
    "process_vm_writev": 311,
    "finit_module": 313,
    "kexec_file_load": 320,
    "bpf": 321,
    "userfaultfd": 323,
    "io_uring_setup": 425,
    "io_uring_enter": 426,
    "io_uring_register": 427,
    "open_tree": 428,
    "move_mount": 429,
    "fsopen": 430,
    "fsconfig": 431,
    "fsmount": 432,
    "fspick": 433,
    "mount_setattr": 442,
}
"""The x86-64 numbers of the calls that answer `EPERM`."""
DENIED = tuple(NUMBERS.values())

SOCKET = 41
SOCKETPAIR = 53
CLONE = 56
CLONE3 = 435
SYSLOG = 103
SYSLOG_ERRNO = errno.EOPNOTSUPP
SETRLIMIT = 160
PRLIMIT64 = 302
RLIMIT_CORE = 4
ALLOWED_FAMILIES = (socket.AF_UNIX, socket.AF_INET, socket.AF_INET6)
NETLINK_ROUTE = 0

type Instruction = tuple[int, int, int, int]


def supported() -> str | None:
    """Why this machine has no filter, or None."""
    machine = platform.machine()
    if machine != "x86_64":
        return f"the seccomp filter exists for x86-64, and this machine is {machine}"
    return None


def _load(offset: int) -> Instruction:
    return (_LOAD_WORD, 0, 0, offset)


def _equal(value: int, *, then: int = 0, otherwise: int = 0) -> Instruction:
    return (_JUMP_EQUAL, then, otherwise, value)


def _answer(value: int) -> Instruction:
    return (_RETURN, 0, 0, value)


def _denied(number: int, error: int) -> list[Instruction]:
    return [_equal(number, otherwise=1), _answer(RET_ERRNO | error)]


def _families(number: int) -> list[Instruction]:
    """The family of `socket` or `socketpair`. Every path returns, so that the
    accumulator holds the call number again for what follows the block."""
    allowed = list(ALLOWED_FAMILIES)
    body: list[Instruction] = [_load(_OFFSET_ARGUMENTS)]
    tail = len(allowed) + 3  # from after the jump to `allow`, in the order below
    for index, family in enumerate(allowed):
        body.append(_equal(family, then=tail - index))
    body += [
        _equal(socket.AF_NETLINK, otherwise=2),
        _load(_OFFSET_ARGUMENTS + 16),
        _equal(NETLINK_ROUTE, then=1),
        _answer(RET_ERRNO | errno.EAFNOSUPPORT),
        _answer(RET_ALLOW),
    ]
    return [_equal(number, otherwise=len(body)), *body]


def _clone() -> list[Instruction]:
    body: list[Instruction] = [
        _load(_OFFSET_ARGUMENTS),
        (_JUMP_SET, 0, 1, CLONE_NAMESPACES),
        _answer(RET_ERRNO | errno.EPERM),
        _answer(RET_ALLOW),
    ]
    return [_equal(CLONE, otherwise=len(body)), *body]


def _setrlimit() -> list[Instruction]:
    """`setrlimit(resource, ...)`: the resource is the first argument."""
    body: list[Instruction] = [
        _load(_OFFSET_ARGUMENTS),
        _equal(RLIMIT_CORE, otherwise=1),
        _answer(RET_ERRNO | errno.EPERM),
        _load(_OFFSET_NUMBER),
    ]
    return [_equal(SETRLIMIT, otherwise=len(body)), *body]


def _prlimit64() -> list[Instruction]:
    """`prlimit64(pid, resource, new_limit, old_limit)`: of any process, and denied when
    it sets the limit; a null `new_limit` (both words zero) only reads."""
    body: list[Instruction] = [
        _load(_OFFSET_SECOND),
        _equal(RLIMIT_CORE, otherwise=5),
        _load(_OFFSET_THIRD),
        _equal(0, otherwise=2),
        _load(_OFFSET_THIRD_HIGH),
        _equal(0, then=1),
        _answer(RET_ERRNO | errno.EPERM),
        _load(_OFFSET_NUMBER),
    ]
    return [_equal(PRLIMIT64, otherwise=len(body)), *body]


def instructions() -> list[Instruction]:
    """The program. Each block ends in a return or falls through to the next, so that
    every jump is short and no block depends on another."""
    program: list[Instruction] = [
        _load(_OFFSET_ARCH),
        _equal(AUDIT_ARCH_X86_64, then=1),
        _answer(RET_KILL_PROCESS),
        _load(_OFFSET_NUMBER),
        (_JUMP_SET, 0, 1, X32_BIT),
        _answer(RET_KILL_PROCESS),
    ]
    for number in DENIED:
        program += _denied(number, errno.EPERM)
    program += _denied(CLONE3, errno.ENOSYS)
    program += _denied(SYSLOG, SYSLOG_ERRNO)
    program += _families(SOCKET)
    program += _families(SOCKETPAIR)
    program += _clone()
    program += _setrlimit()
    program += _prlimit64()
    program.append(_answer(RET_ALLOW))
    return program


def program() -> bytes:
    """The compiled filter: an array of `struct sock_filter`."""
    return b"".join(struct.pack("<HBBI", *item) for item in instructions())


def digest() -> str:
    """The digest of the compiled filter."""
    return sha256_text(program())
