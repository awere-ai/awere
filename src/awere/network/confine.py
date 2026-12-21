"""The confinement of the mediator's processes (Architecture §7, Mediator processes and record release).

Each process is a child of `awere`, not dumpable, in a Landlock domain of its own and
under a seccomp allow-list of its own, applied by `confine` before the process starts a
thread or reads a byte it serves. Neither layer can enforce destinations (Landlock knows
ports, a classic filter cannot read an address behind a pointer); the broker does.

**The filters,** compiled here to classic BPF as `awere.sandbox.seccomp` is, one program
per role, with their digests (`digest`). Any architecture but x86-64 and any number with
the x32 bit kill the process. Seven calls are allowed with their arguments checked in
the parsing and the credential filter: `sendto` with no address and no `MSG_FASTOPEN`,
`sendmsg` with no `MSG_FASTOPEN`, `clone` with `CLONE_THREAD`, `prctl` for the thread
name only, `tgkill` within the process's own, and `fcntl` and `ioctl` except the
commands that name a process to signal (`F_SETOWN`, `F_SETSIG`, `F_SETOWN_EX`;
`FIOSETOWN`, `SIOCSPGRP`), so that no descriptor makes the kernel signal another process
for it, which below Landlock ABI 6 nothing else holds; `clone3` answers `ENOSYS`, so
that libc falls back on `clone`, and every call off the list answers `EPERM`. The lists
limit each process to its role: the
parsing list outright, the credential list without `accept`, `accept4` and the file
calls. The broker's is the credential list without threads (`clone` is off it), with
`connect` and `socket` for TCP only: `AF_INET` or `AF_INET6`, `SOCK_STREAM`, and the
protocol 0 or `IPPROTO_TCP`, so that no other stream protocol (MPTCP, SCTP) passes
round Landlock's TCP port rule. It resolves names over TCP, so it needs no datagram
socket and no file.

**Resources.** Each process's address space is bounded (`MEMORY`, `RLIMIT_AS`), so that
what it is made to hold ends in a refusal of its own and not in the host's OOM killer,
and the parsing process's files are bounded in size (`FILE_BYTES`, `RLIMIT_FSIZE`, with
`SIGXFSZ` ignored), so that its scratch directory cannot fill the disk with one file.

**Landlock,** ABI 4 at least, else `Unconfined` (`mediator_unconfined`): every file right
and TCP bind and connect are handled, and at ABI 6 abstract Unix sockets and signals are
scoped. The parsing process may read the interpreter, its libraries and the framework's
code, and may make, write and remove files in one private directory of its own, where it
writes a leaf certificate to load it (`awere.network.tls`); the credential process and the
broker get no file rule; only the broker gets connect rules, for the ports of its table.

A filter holds the process's own number for `tgkill`, so a digest is of the program for
the number 0.
"""

from __future__ import annotations

import ctypes
import errno
import os
import resource
import signal
import socket
import struct
from collections.abc import Iterable, Sequence
from enum import Enum

from awere.base.digest import sha256_text

AUDIT_ARCH_X86_64 = 0xC000003E
X32_BIT = 0x40000000
RET_KILL_PROCESS = 0x80000000
RET_ERRNO = 0x00050000
RET_ALLOW = 0x7FFF0000

_LOAD = 0x20  # BPF_LD | BPF_W | BPF_ABS
_EQUAL = 0x15  # BPF_JMP | BPF_JEQ | BPF_K
_SET = 0x45  # BPF_JMP | BPF_JSET | BPF_K
_AND = 0x54  # BPF_ALU | BPF_AND | BPF_K
_RETURN = 0x06

_NUMBER, _ARCH = 0, 4


def _argument(index: int) -> int:
    return 16 + 8 * index


CLONE_THREAD = 0x00010000
F_SETOWN, F_SETSIG, F_SETOWN_EX = 8, 10, 15
FIOSETOWN, SIOCSPGRP = 0x8901, 0x8902
IPPROTO_TCP = 6
MSG_FASTOPEN = 0x20000000
PR_SET_NAME, PR_GET_NAME = 15, 16
SOCK_TYPE_MASK = 0xF

NUMBERS = {
    "read": 0,
    "write": 1,
    "close": 3,
    "stat": 4,
    "fstat": 5,
    "lstat": 6,
    "poll": 7,
    "lseek": 8,
    "mmap": 9,
    "mprotect": 10,
    "munmap": 11,
    "brk": 12,
    "rt_sigaction": 13,
    "rt_sigprocmask": 14,
    "rt_sigreturn": 15,
    "ioctl": 16,
    "pread64": 17,
    "pwrite64": 18,
    "access": 21,
    "select": 23,
    "sched_yield": 24,
    "mremap": 25,
    "madvise": 28,
    "dup": 32,
    "dup2": 33,
    "nanosleep": 35,
    "getpid": 39,
    "socket": 41,
    "connect": 42,
    "accept": 43,
    "sendto": 44,
    "recvfrom": 45,
    "sendmsg": 46,
    "recvmsg": 47,
    "shutdown": 48,
    "getsockname": 51,
    "getpeername": 52,
    "setsockopt": 54,
    "getsockopt": 55,
    "clone": 56,
    "exit": 60,
    "uname": 63,
    "fcntl": 72,
    "getcwd": 79,
    "unlink": 87,
    "readlink": 89,
    "gettimeofday": 96,
    "getuid": 102,
    "getgid": 104,
    "geteuid": 107,
    "getegid": 108,
    "sigaltstack": 131,
    "prctl": 157,
    "gettid": 186,
    "futex": 202,
    "sched_getaffinity": 204,
    "getdents64": 217,
    "set_tid_address": 218,
    "restart_syscall": 219,
    "clock_gettime": 228,
    "clock_nanosleep": 230,
    "exit_group": 231,
    "epoll_wait": 232,
    "epoll_ctl": 233,
    "tgkill": 234,
    "openat": 257,
    "newfstatat": 262,
    "unlinkat": 263,
    "pselect6": 270,
    "ppoll": 271,
    "set_robust_list": 273,
    "epoll_pwait": 281,
    "accept4": 288,
    "eventfd2": 290,
    "epoll_create1": 291,
    "dup3": 292,
    "pipe2": 293,
    "getrandom": 318,
    "statx": 332,
    "rseq": 334,
    "clone3": 435,
    "faccessat2": 439,
}
"""The x86-64 numbers of the calls the filters name."""

PARSING: list[str] = list(
    (
        "read write close fstat lseek mmap mprotect munmap brk rt_sigaction rt_sigprocmask"
        " rt_sigreturn pread64 pwrite64 poll mremap madvise dup dup2 dup3 nanosleep"
        " getpid recvfrom recvmsg shutdown getsockname getpeername setsockopt getsockopt"
        " exit uname getcwd readlink getuid getgid geteuid getegid sigaltstack gettid"
        " futex sched_getaffinity getdents64 restart_syscall clock_gettime clock_nanosleep"
        " exit_group epoll_wait epoll_ctl openat newfstatat unlinkat unlink pselect6 ppoll"
        " set_robust_list epoll_pwait accept4 eventfd2 epoll_create1 pipe2 accept getrandom"
        " statx rseq faccessat2 sched_yield gettimeofday select set_tid_address access stat"
        " lstat"
    ).split()
)
"""The calls the parsing process makes outright."""
FILE_CALLS = frozenset(
    "openat newfstatat unlinkat unlink statx faccessat2 access stat lstat getdents64"
    " readlink getcwd".split()
)
CREDENTIAL: list[str] = [
    name for name in PARSING if name not in FILE_CALLS | {"accept", "accept4"}
]
BROKER: list[str] = [*CREDENTIAL, "connect"]


class Role(Enum):
    PARSING = "parsing"
    CREDENTIAL = "credential"
    BROKER = "broker"


type Instruction = tuple[int, int, int, int]


def _load(offset: int) -> Instruction:
    return (_LOAD, 0, 0, offset)


def _answer(value: int) -> Instruction:
    return (_RETURN, 0, 0, value)


def _sendto() -> list[Instruction]:
    return [
        _load(_argument(4)),
        (_EQUAL, 1, 0, 0),
        _answer(RET_ERRNO | errno.EPERM),
        _load(_argument(4) + 4),
        (_EQUAL, 1, 0, 0),
        _answer(RET_ERRNO | errno.EPERM),
        _load(_argument(3)),
        (_SET, 0, 1, MSG_FASTOPEN),
        _answer(RET_ERRNO | errno.EPERM),
        _answer(RET_ALLOW),
    ]


def _sendmsg() -> list[Instruction]:
    return [
        _load(_argument(2)),
        (_SET, 0, 1, MSG_FASTOPEN),
        _answer(RET_ERRNO | errno.EPERM),
        _answer(RET_ALLOW),
    ]


def _clone() -> list[Instruction]:
    return [
        _load(_argument(0)),
        (_SET, 1, 0, CLONE_THREAD),
        _answer(RET_ERRNO | errno.EPERM),
        _answer(RET_ALLOW),
    ]


def _prctl() -> list[Instruction]:
    return [
        _load(_argument(0)),
        (_EQUAL, 2, 0, PR_SET_NAME),
        (_EQUAL, 1, 0, PR_GET_NAME),
        _answer(RET_ERRNO | errno.EPERM),
        _answer(RET_ALLOW),
    ]


def _tgkill(pid: int) -> list[Instruction]:
    return [
        _load(_argument(0)),
        (_EQUAL, 1, 0, pid),
        _answer(RET_ERRNO | errno.EPERM),
        _answer(RET_ALLOW),
    ]


def _socket() -> list[Instruction]:
    """TCP of `AF_INET` and `AF_INET6`: the family, the type without its flags, and the
    protocol, 0 or `IPPROTO_TCP`."""
    return [
        _load(_argument(0)),
        (_EQUAL, 1, 0, socket.AF_INET),
        (_EQUAL, 0, 8, socket.AF_INET6),
        _load(_argument(1)),
        (_AND, 0, 0, SOCK_TYPE_MASK),
        (_EQUAL, 0, 4, socket.SOCK_STREAM),
        _load(_argument(2)),
        (_EQUAL, 1, 0, 0),
        (_EQUAL, 0, 1, IPPROTO_TCP),
        _answer(RET_ALLOW),
        _answer(RET_ERRNO | errno.EPERM),
        _answer(RET_ERRNO | errno.EAFNOSUPPORT),
    ]


def _refusing(*commands: int) -> list[Instruction]:
    """A call allowed unless its second argument is one of `commands`; the kernel reads
    it as an `unsigned int`, so the low word is the whole of it."""
    count = len(commands)
    return [
        _load(_argument(1)),
        *((_EQUAL, count - at, 0, command) for at, command in enumerate(commands)),
        _answer(RET_ALLOW),
        _answer(RET_ERRNO | errno.EPERM),
    ]


def _special(role: Role, pid: int) -> list[tuple[str, list[Instruction]]]:
    blocks = [("sendto", _sendto()), ("sendmsg", _sendmsg())]
    if role is not Role.BROKER:
        blocks += [("clone", _clone())]
    blocks += [
        ("prctl", _prctl()),
        ("tgkill", _tgkill(pid)),
        ("fcntl", _refusing(F_SETOWN, F_SETSIG, F_SETOWN_EX)),
        ("ioctl", _refusing(FIOSETOWN, SIOCSPGRP)),
        ("clone3", [_answer(RET_ERRNO | errno.ENOSYS)]),
    ]
    if role is Role.BROKER:
        blocks += [("socket", _socket())]
    return blocks


def outright(role: Role) -> list[str]:
    """The calls `role` makes with any arguments."""
    if role is Role.PARSING:
        return PARSING
    return CREDENTIAL if role is Role.CREDENTIAL else BROKER


def instructions(role: Role, pid: int = 0) -> list[Instruction]:
    program: list[Instruction] = [
        _load(_ARCH),
        (_EQUAL, 1, 0, AUDIT_ARCH_X86_64),
        _answer(RET_KILL_PROCESS),
        _load(_NUMBER),
        (_SET, 0, 1, X32_BIT),
        _answer(RET_KILL_PROCESS),
    ]
    for name, block in _special(role, pid):
        program.append((_EQUAL, 0, len(block), NUMBERS[name]))
        program += block
    allowed = sorted(NUMBERS[name] for name in outright(role))
    for position, number in enumerate(allowed):
        program.append((_EQUAL, len(allowed) - position, 0, number))
    program += [_answer(RET_ERRNO | errno.EPERM), _answer(RET_ALLOW)]
    return program


def program(role: Role, pid: int = 0) -> bytes:
    return b"".join(struct.pack("<HBBI", *item) for item in instructions(role, pid))


def digest(role: Role) -> str:
    return sha256_text(program(role))


# The kernel ------------------------------------------------------------------------

_PR_SET_DUMPABLE = 4
_PR_SET_NO_NEW_PRIVS = 38
_PR_SET_SECCOMP = 22
_SECCOMP_MODE_FILTER = 2
_SYS_CREATE_RULESET, _SYS_ADD_RULE, _SYS_RESTRICT_SELF = 444, 445, 446
_QUERY_ABI = 1
_RULE_PATH_BENEATH, _RULE_NET_PORT = 1, 2
_EXECUTE, _WRITE_FILE, _READ_FILE, _READ_DIR = 1 << 0, 1 << 1, 1 << 2, 1 << 3
_REMOVE_FILE, _MAKE_REG = 1 << 5, 1 << 8
_TRUNCATE, _IOCTL_DEV = 1 << 14, 1 << 15
_OWN_FILES = _READ_FILE | _READ_DIR | _WRITE_FILE | _REMOVE_FILE | _MAKE_REG | _TRUNCATE
_FILE_RIGHTS = _EXECUTE | _WRITE_FILE | _READ_FILE | _TRUNCATE | _IOCTL_DEV
_BIND_TCP, _CONNECT_TCP = 1, 2
_SCOPE_ABSTRACT, _SCOPE_SIGNAL = 1, 2
MINIMUM_ABI = 4
"""Below it Landlock has no port rule (`mediator_unconfined`)."""
MEMORY = {Role.PARSING: 8 << 30, Role.CREDENTIAL: 4 << 30, Role.BROKER: 1 << 30}
"""The address space of each process (`RLIMIT_AS`)."""
FILE_BYTES = 1 << 20
"""The largest file the parsing process may write (`RLIMIT_FSIZE`): a leaf is 2 KB."""
_M_ARENA_MAX = -8
ARENAS = 4
"""The allocator's arenas: each reserves address space of its own."""


class Unconfined(OSError):
    """A process cannot be confined here (`mediator_unconfined`)."""


def _libc() -> ctypes.CDLL:
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    return libc


def landlock_abi() -> int:
    """The Landlock ABI of this kernel; 0 without Landlock."""
    found = _libc().syscall(ctypes.c_long(_SYS_CREATE_RULESET), None, 0, _QUERY_ABI)
    return max(int(found), 0)


def _handled_fs(abi: int) -> int:
    rights = (1 << 13) - 1
    if abi >= 2:
        rights |= 1 << 13  # refer
    if abi >= 3:
        rights |= _TRUNCATE
    if abi >= 5:
        rights |= _IOCTL_DEV
    return rights


def limit(role: Role) -> None:
    """The resource bounds of `role`, which the filter then keeps from being raised."""
    _libc().mallopt(_M_ARENA_MAX, ARENAS)
    resource.setrlimit(resource.RLIMIT_AS, (MEMORY[role], MEMORY[role]))
    if role is Role.PARSING:
        signal.signal(signal.SIGXFSZ, signal.SIG_IGN)  # a write past it fails instead
        resource.setrlimit(resource.RLIMIT_FSIZE, (FILE_BYTES, FILE_BYTES))


def _fail(what: str) -> Unconfined:
    number = ctypes.get_errno()
    return Unconfined(number, f"{what}: {os.strerror(number)}")


def _landlock(
    libc: ctypes.CDLL,
    abi: int,
    read: Iterable[str],
    ports: Sequence[int],
    write: Iterable[str] = (),
) -> None:
    handled = _handled_fs(abi)
    attributes = struct.pack("=QQ", handled, _BIND_TCP | _CONNECT_TCP)
    if abi >= 6:
        attributes += struct.pack("=Q", _SCOPE_ABSTRACT | _SCOPE_SIGNAL)
    ruleset = libc.syscall(
        ctypes.c_long(_SYS_CREATE_RULESET), attributes, len(attributes), 0
    )
    if ruleset < 0:
        raise _fail("landlock_create_ruleset")
    try:
        for path in read:
            try:
                descriptor = os.open(path, os.O_PATH | os.O_CLOEXEC)
            except FileNotFoundError:
                continue
            try:
                directory = os.path.isdir(path)
                access = (_EXECUTE | _READ_FILE | (_READ_DIR if directory else 0)) & (
                    handled if directory else handled & _FILE_RIGHTS
                )
                rule = struct.pack("=Qi", access, descriptor)
                if libc.syscall(
                    ctypes.c_long(_SYS_ADD_RULE), ruleset, _RULE_PATH_BENEATH, rule, 0
                ):
                    raise _fail(f"landlock_add_rule {path}")
            finally:
                os.close(descriptor)
        for path in write:
            descriptor = os.open(path, os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
            try:
                rule = struct.pack("=Qi", _OWN_FILES & handled, descriptor)
                if libc.syscall(
                    ctypes.c_long(_SYS_ADD_RULE), ruleset, _RULE_PATH_BENEATH, rule, 0
                ):
                    raise _fail(f"landlock_add_rule {path}")
            finally:
                os.close(descriptor)
        for port in ports:
            rule = struct.pack("=QQ", _CONNECT_TCP, port)
            if libc.syscall(
                ctypes.c_long(_SYS_ADD_RULE), ruleset, _RULE_NET_PORT, rule, 0
            ):
                raise _fail(f"landlock_add_rule port {port}")
        if libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0):
            raise _fail("no_new_privs")
        if libc.syscall(ctypes.c_long(_SYS_RESTRICT_SELF), ruleset, 0):
            raise _fail("landlock_restrict_self")
    finally:
        os.close(ruleset)


def confine(
    role: Role,
    *,
    read: Iterable[str] = (),
    ports: Sequence[int] = (),
    write: Iterable[str] = (),
    without_landlock: bool = False,
) -> None:
    """Confine this process as `role`: not dumpable, Landlock, its resource bounds
    (`limit`), then the filter. Call it with one thread, before anything the process
    serves is read.

    Raises:
        Unconfined: a layer cannot be applied; the process must not go on.
    """
    if role is not Role.PARSING and (tuple(read) or tuple(write)):
        raise ValueError("only the parsing process reads files")
    if role is not Role.BROKER and ports:
        raise ValueError("only the broker connects")
    libc = _libc()
    if libc.prctl(_PR_SET_DUMPABLE, 0, 0, 0, 0):
        raise _fail("not dumpable")
    if without_landlock:
        if libc.prctl(38, 1, 0, 0, 0):  # PR_SET_NO_NEW_PRIVS
            raise _fail("no new privileges")
    else:
        abi = landlock_abi()
        if abi < MINIMUM_ABI:
            raise Unconfined(
                errno.ENOSYS, f"Landlock ABI {abi}; the mediator needs {MINIMUM_ABI}"
            )
        _landlock(libc, abi, read, ports, write)
    try:
        limit(role)
    except (OSError, ValueError) as error:
        raise Unconfined(errno.EPERM, f"resource bounds: {error}") from error
    compiled = program(role, os.getpid())
    buffer = ctypes.create_string_buffer(compiled)
    header = struct.pack("HxxxxxxQ", len(compiled) // 8, ctypes.addressof(buffer))
    if libc.prctl(_PR_SET_SECCOMP, _SECCOMP_MODE_FILTER, header, 0, 0):
        raise _fail("seccomp")
