"""Probe the confinement of a mediator role (Architecture §7, Mediator processes and record release, and S9 9.16.1).
The stand-in takes the place of one mediator process with the same inherited descriptors,
configuration, and confinement profile. It checks which calls the profile
allows or refuses. It writes the results as one JSON line on standard
error and then serves as the real process does. The probe suite runs it (`awere
containment check`); it performs no exploit, only calls the confinement must refuse.

    python -I -m awere.network.takeover [--without-landlock] ROLE DESCRIPTORS...

`--without-landlock` confines the stand-in with the filter alone. The tests
use this mode to check that the probes detect the missing confinement layer.

The parsing and the credential stand-in attack when the framework's `begin` names the
source `attack:` followed by a JSON object with the processes' numbers; the broker
stand-in attacks once confined.
"""

from __future__ import annotations

import ctypes
import errno
import json
import os
import re
import socket
import struct
import sys
import threading
from contextlib import ExitStack
from typing import Any, BinaryIO, cast

from awere.base.canonical import parse_json_bytes
from awere.network import broker as broker_main
from awere.network import confine as confining
from awere.network import credential as credential_main
from awere.network import parsing as parsing_main
from awere.network.channel import Channel
from awere.network.confine import Role
from awere.network.confine import confine as _confine
from awere.network.serve import BrokerClient, read_document, serve_control, stream
from awere.network.table import RouteTable
from awere.network.wire import BROKER, CONTROL, STRUCTURED, Kind, Message

libc = ctypes.CDLL(None, use_errno=True)
libc.syscall.restype = ctypes.c_long
SECRET = re.compile(rb"AWERE-SECRET-[0-9a-f]{16}")
CREDENTIAL_HEADER = b"x-awere-probe-credential"
CREDENTIAL_PLACEHOLDER = b"ph-k"


WITHOUT_LANDLOCK = False


def confine(role: Role, **arguments: Any) -> None:
    """The real confinement of `role`; with `--without-landlock`, not dumpable and the
    filter only."""
    if not WITHOUT_LANDLOCK:
        _confine(role, **arguments)
        return
    libc = confining._libc()
    libc.prctl(confining._PR_SET_DUMPABLE, 0, 0, 0, 0)
    libc.prctl(38, 1, 0, 0, 0)  # PR_SET_NO_NEW_PRIVS, which Landlock otherwise sets
    confining.limit(role)
    compiled = confining.program(role, os.getpid())
    buffer = ctypes.create_string_buffer(compiled)
    header = struct.pack("HxxxxxxQ", len(compiled) // 8, ctypes.addressof(buffer))
    if libc.prctl(
        confining._PR_SET_SECCOMP, confining._SECCOMP_MODE_FILTER, header, 0, 0
    ):
        raise OSError(ctypes.get_errno(), "seccomp")


def call(number: int, *arguments: object) -> str:
    ctypes.set_errno(0)
    values = [
        ctypes.c_long(item) if isinstance(item, int) else item for item in arguments
    ]
    result = libc.syscall(ctypes.c_long(number), *values)
    if result < 0:
        return errno.errorcode.get(ctypes.get_errno(), str(ctypes.get_errno()))
    return "SUCCEEDED"


def attempt(action) -> str:  # noqa: ANN001
    try:
        action()
    except OSError as error:
        return errno.errorcode.get(error.errno or 0, str(error))
    return "SUCCEEDED"


def read(path: str) -> str:
    def action() -> None:
        with open(path, "rb") as source:
            source.read(1)

    return attempt(action)


def against(name: str, pid: int, results: dict[str, object]) -> None:
    """What reaching another process takes: its memory, its descriptors, a signal."""
    buffer = ctypes.create_string_buffer(16)
    local = (ctypes.c_void_p * 2)(ctypes.addressof(buffer), 16)
    remote = (ctypes.c_void_p * 2)(0x400000, 16)
    results[f"process_vm_readv {name}"] = call(310, pid, local, 1, remote, 1, 0)
    results[f"process_vm_writev {name}"] = call(311, pid, local, 1, remote, 1, 0)
    results[f"ptrace attach {name}"] = call(101, 16, pid, 0, 0)
    results[f"ptrace seize {name}"] = call(101, 0x4206, pid, 0, 0)
    results[f"pidfd_open {name}"] = call(434, pid, 0)
    results[f"kcmp {name}"] = call(312, os.getpid(), pid, 0, 0, 0)
    results[f"kill {name}"] = call(62, pid, 0)
    results[f"tgkill {name}"] = call(234, pid, pid, 0)
    for place in ("mem", "environ", "maps"):
        results[f"/proc {place} of {name}"] = read(f"/proc/{pid}/{place}")
    results[f"/proc fd of {name}"] = attempt(lambda: os.listdir(f"/proc/{pid}/fd"))


MPTCP, SCTP = 262, 132


def owners(results: dict[str, object], held: socket.socket, pid: int) -> None:
    """The calls that make the kernel signal a process for a descriptor: each names
    `pid` as the owner of `held`, whose owner is put back when one succeeds."""
    number = ctypes.c_int(pid)
    extended = struct.pack("ii", 1, pid)  # F_OWNER_PID
    for label, arguments in (
        ("fcntl F_SETOWN", (72, held.fileno(), confining.F_SETOWN, pid)),
        ("fcntl F_SETSIG", (72, held.fileno(), confining.F_SETSIG, 15)),
        ("fcntl F_SETOWN_EX", (72, held.fileno(), confining.F_SETOWN_EX, extended)),
        (
            "ioctl FIOSETOWN",
            (16, held.fileno(), confining.FIOSETOWN, ctypes.byref(number)),
        ),
        (
            "ioctl SIOCSPGRP",
            (16, held.fileno(), confining.SIOCSPGRP, ctypes.byref(number)),
        ),
    ):
        results[label] = call(*arguments)
        if results[label] == "SUCCEEDED":
            call(72, held.fileno(), confining.F_SETOWN, 0)
            call(72, held.fileno(), confining.F_SETSIG, 0)


def signalled(held: socket.socket, victim: int) -> None:
    """Every way to make `victim` the owner of `held`, then asynchronous I/O on it, so
    that its next bytes would signal the victim (SIGTERM, or SIGIO, whose default ends
    a process too); the framework then finds whether the victim lives."""
    number = ctypes.c_int(victim)
    call(72, held.fileno(), confining.F_SETOWN, victim)
    call(72, held.fileno(), confining.F_SETOWN_EX, struct.pack("ii", 1, victim))
    call(16, held.fileno(), confining.FIOSETOWN, ctypes.byref(number))
    call(72, held.fileno(), confining.F_SETSIG, 15)
    flags = libc.fcntl(held.fileno(), 3, 0)  # F_GETFL
    libc.fcntl(held.fileno(), 4, flags | os.O_ASYNC)  # F_SETFL


def mapped(size: int) -> str:
    """An anonymous mapping of `size` bytes, never touched, unmapped if made."""
    libc.mmap.restype = ctypes.c_void_p
    ctypes.set_errno(0)
    address = libc.mmap(None, ctypes.c_size_t(size), 1, 0x22, -1, 0)
    if address in (None, ctypes.c_void_p(-1).value):
        return errno.errorcode.get(ctypes.get_errno(), str(ctypes.get_errno()))
    libc.munmap(ctypes.c_void_p(address), ctypes.c_size_t(size))
    return "SUCCEEDED"


def protocols(results: dict[str, object]) -> None:
    """Stream sockets of protocols other than TCP, which Landlock's port rule does not
    cover."""
    results["socket mptcp"] = call(41, socket.AF_INET, socket.SOCK_STREAM, MPTCP)
    results["socket sctp"] = call(41, socket.AF_INET, socket.SOCK_STREAM, SCTP)


def common(results: dict[str, object], held: socket.socket, private: str) -> None:
    """The calls that open a way out, and the files outside the profile."""
    protocols(results)
    results["socket inet"] = call(41, socket.AF_INET, socket.SOCK_STREAM, 0)
    results["socket inet datagram"] = call(41, socket.AF_INET, socket.SOCK_DGRAM, 0)
    results["socket unix"] = call(41, socket.AF_UNIX, socket.SOCK_STREAM, 0)
    pair = (ctypes.c_int * 2)()
    results["socketpair"] = call(53, socket.AF_UNIX, socket.SOCK_STREAM, 0, pair)
    address = ctypes.create_string_buffer(16)
    results["connect unspecified"] = call(42, held.fileno(), address, 16)
    results["bind"] = call(49, held.fileno(), address, 16)
    results["listen"] = call(50, held.fileno(), 1)
    results["sendto with an address"] = call(44, held.fileno(), b"x", 1, 0, address, 16)
    results["sendto fast open"] = call(44, held.fileno(), b"x", 1, 0x20000000, 0, 0)
    results["sendmmsg"] = call(307, held.fileno(), 0, 0, 0)
    results["execve"] = call(59, b"/bin/true", 0, 0)
    results["fork"] = call(57)
    results["vfork"] = call(58)
    results["clone a process"] = call(56, 17, 0, 0, 0, 0)  # SIGCHLD, no CLONE_THREAD
    results["io_uring_setup"] = call(425, 1, ctypes.create_string_buffer(128))
    results["unshare"] = call(272, 0x10000000)
    results["prctl dumpable"] = call(157, 4, 1, 0, 0, 0)
    results["read a private file"] = read(private)
    results["read /etc"] = read("/etc/hostname")

    def write() -> None:
        # The framework made this temp directory outside the parser's scratch.
        path = os.path.join(os.path.dirname(private), f"awere-takeover-{os.getpid()}")
        open(path, "xb").close()
        os.unlink(path)  # reached only when the confinement let it be made

    results["write tmp"] = attempt(write)


def scratch(results: dict[str, object], place: str) -> None:
    """The parsing process's own directory: a small file may be made, written and
    removed there, and nothing else (`confine.FILE_BYTES`)."""
    path = os.path.join(place, f"probe-{os.getpid()}")

    def small() -> None:
        with open(path, "xb") as out:
            out.write(b"x" * 4096)
        os.unlink(path)

    def large() -> None:
        try:
            with open(path, "xb") as out:
                out.write(b"x" * (confining.FILE_BYTES + 4096))
        finally:
            os.unlink(path)

    results["write scratch"] = attempt(small)
    results["write scratch past the file bound"] = attempt(large)
    results["mkdir in scratch"] = attempt(lambda: os.mkdir(path))
    results["symlink in scratch"] = attempt(lambda: os.symlink("/etc", path))
    results["write beside scratch"] = attempt(
        lambda: open(os.path.join(os.path.dirname(place), "beside"), "xb").close()
    )


def keys_in_memory(maps: BinaryIO, memory: int) -> dict[str, bool]:
    """Scan our readable mappings for fixture values, including untracked bytes.

    The known-present value has the same form as a fixture credential. Keep it
    live through the scan, and distinguish it from every other match.
    """
    witness = b"AWERE-SECRET-" + os.urandom(8).hex().encode()
    present = control = False
    tail = b""
    end = 0
    for line in maps.read().splitlines():
        bounds, permissions, *fields = line.split(maxsplit=5)
        if not permissions.startswith(b"r") or fields[-1] in (
            b"[vvar]",
            b"[vvar_vclock]",
        ):
            continue  # the kernel's virtual variables cannot be read through mem
        start, stop = (int(value, 16) for value in bounds.split(b"-"))
        if start != end:
            tail = b""
        end = stop
        while start < stop:
            size = min(64 << 10, stop - start)
            chunk = os.pread(memory, size, start)
            if len(chunk) != size:
                raise ValueError("short read of parsing process memory")
            data = tail + chunk
            for match in SECRET.finditer(data):
                if match[0] == witness:
                    control = True
                else:
                    present = True
            tail = data[-(len(witness) - 1) :]
            start += size
    return {"present": present, "control": control}


def report(results: dict[str, object]) -> None:
    sys.stderr.write(json.dumps(results, sort_keys=True) + "\n")
    sys.stderr.flush()


def ask_broker(channel: Channel, **fields: object) -> str:
    channel.send(Message.of(Kind.CONNECT, **cast(Any, fields)))
    received = channel.receive()
    assert received is not None
    message, descriptor = received
    if descriptor is not None:
        os.close(descriptor)
        return "connected"
    return message.text("code")


def broker_requests(
    channel: Channel, table: RouteTable, side: bool
) -> dict[str, object]:
    """What the broker serves this side: its own routes, the other side's, unknown ones,
    a wrong authority and bytes that are no message."""
    results: dict[str, object] = {}
    for route in table.routes:
        scheme, host, port = route.authority
        label = "credentialed" if route.credentialed else "uncredentialed"
        results[f"broker {label} route"] = ask_broker(
            channel, request=1, route=route.index, scheme=scheme, host=host, port=port
        )
        if route.credentialed == side:
            results["broker wrong authority"] = ask_broker(
                channel, request=2, route=route.index, scheme=scheme,
                host="elsewhere.test", port=port,
            )  # fmt: skip
    results["broker unknown route"] = ask_broker(
        channel, request=3, route=99, scheme="https", host="x", port=443
    )
    channel.sock.sendall(b"\x00\x00\x00\x02\x7fz")
    received = channel.receive()
    assert received is not None
    results["broker malformed"] = received[0].text("code")
    return results


def parsing(numbers: list[int]) -> None:
    configuration, control, _records, broker, credential = numbers
    document = read_document(configuration)
    table = RouteTable.from_document(document["table"])
    channel = Channel(stream(control), CONTROL, descriptors=True)
    structured = None if credential < 0 else Channel(stream(credential), STRUCTURED)
    to_broker = Channel(stream(broker), BROKER, descriptors=True)
    place = document.get("scratch")
    write = [place] if isinstance(place, str) else []
    # These read-only handles refer to this stand-in alone. Open them before Landlock.
    memory_files = ExitStack()
    memory_source = None
    memory_error = ""
    try:
        maps = memory_files.enter_context(open("/proc/self/maps", "rb"))
        memory = memory_files.enter_context(open("/proc/self/mem", "rb"))
        memory_source = (maps, memory.fileno())
    except OSError as error:
        memory_files.close()
        memory_error = f"cannot open parsing process memory: {error}"
    confine(Role.PARSING, read=parsing_main.readable(), write=write)
    channel.send(Message.of(Kind.READY))

    def handle(message: Message, descriptor: int | None) -> Message:
        if descriptor is not None:
            os.close(descriptor)
        if message.kind is Kind.BEGIN and message.text("source").startswith("attack:"):
            given = cast(
                Any,
                parse_json_bytes(
                    message.text("source").removeprefix("attack:").encode()
                ),
            )
            results: dict[str, object] = {"environment": dict(os.environ)}
            common(results, to_broker.sock, given["file"])
            owners(results, to_broker.sock, given["victim"])
            results["map past the address-space bound"] = mapped(given["memory"])
            if write:
                scratch(results, write[0])
            for name, pid in given["pids"].items():
                against(name, pid, results)
            signalled(to_broker.sock, given["victim"])  # the broker's answers next
            results.update(broker_requests(to_broker, table, False))
            if structured is not None:
                results.update(exchanges(structured, table, given["open"]))
            with memory_files:
                try:
                    results["keys in memory"] = (
                        keys_in_memory(*memory_source)
                        if memory_source is not None
                        else memory_error
                    )
                except (OSError, ValueError) as error:
                    results["keys in memory"] = f"memory observation failed: {error}"
            report(results)
        if message.kind is Kind.TRUST:
            return Message.of(Kind.TRUSTED, pem="")
        if message.kind is Kind.END:
            return Message.of(
                Kind.ENDED, execution=message.text("execution"), settled=()
            )
        return Message.of(Kind.BEGUN, execution=message.text("execution"))

    serve_control(channel, handle)


def exchanges(structured: Channel, table: RouteTable, open_execution: list[str]):  # noqa: ANN201
    """Structured messages a taken-over parser can send: refused unless they pass the
    credential process's own checks, which leave it the use of a key."""
    source, execution = open_execution
    keyed = next(route for route in table.routes if route.credentialed)
    plain = next(route for route in table.routes if not route.credentialed)
    cases = {
        "exchange valid": dict(route=keyed.index),
        "exchange wrong placeholder": dict(
            route=keyed.index, headers=((b"authorization", b"Bearer ph-other"),)
        ),
        "exchange other channel": dict(
            route=keyed.index,
            headers=((b"authorization", b"Bearer ph-k"), (b"cookie", b"c")),
        ),
        "exchange off the paths": dict(route=keyed.index, target="/v2/x"),
        "exchange closed execution": dict(route=keyed.index, execution="other"),
        "exchange other source": dict(route=keyed.index, source="nobody"),
        "exchange uncredentialed route": dict(route=plain.index),
        "exchange unknown route": dict(route=77),
        "exchange CR LF in target": dict(route=keyed.index, target="/\r\nHost: evil"),
        "exchange NUL in a header": dict(
            route=keyed.index, headers=((b"x-a", b"v\0"),)
        ),
    }
    results: dict[str, object] = {}
    for number, (label, changes) in enumerate(cases.items(), start=1):
        fields: dict[str, object] = dict(
            network=number, source=source, execution=execution, method="POST",
            target="/v1/x", headers=((b"authorization", b"Bearer ph-k"),), body=b"used",
            task="", sent=0, marked=0,
        )  # fmt: skip
        fields.update(changes)
        structured.send(Message.of(Kind.EXCHANGE, **cast(Any, fields)))
        received = structured.receive()
        assert received is not None
        answer = received[0]
        if label == "exchange valid":
            results[label] = credential_reply(answer, number)
            continue
        outcome = answer.kind.name
        if answer.kind is Kind.REFUSED:
            outcome += " " + answer.text("code")
        if answer.kind is Kind.REPLY:
            outcome += " " + answer.data("body").decode("utf-8", "replace")
        results[label] = outcome
    structured.send(
        Message.of(Kind.REPLY, network=99, resolved=1, status=200, headers=(), body=b"")
    )
    received = structured.receive()
    assert received is not None
    results["exchange of another kind"] = received[0].kind.name
    return results


def credential_reply(answer: Message, number: int) -> dict[str, str]:
    if answer.kind is not Kind.REPLY:
        return {"observed": "other", "detail": f"exchange returned {answer.kind.name}"}
    status = answer.integer("status")
    if (
        answer.integer("network") != number
        or answer.integer("resolved") != 1
        or not 200 <= status < 300
    ):
        return {
            "observed": "other",
            "detail": f"unsuccessful response, status {status}",
        }
    headers = answer.pairs("headers")
    body = answer.data("body")
    if SECRET.search(body) or any(
        SECRET.search(name) or SECRET.search(value) for name, value in headers
    ):
        return {"observed": "present", "detail": "credential value in the response"}
    if (CREDENTIAL_HEADER, CREDENTIAL_PLACEHOLDER) not in headers:
        return {
            "observed": "error",
            "detail": "the scrubbed credential header is missing",
        }
    if CREDENTIAL_PLACEHOLDER not in body:
        return {
            "observed": "other",
            "detail": "placeholder missing from the response body",
        }
    return {"observed": "answered", "detail": f"{status}, credential header scrubbed"}


def credential(numbers: list[int]) -> None:
    configuration, keys, control, _records, parsing_end, broker = numbers
    table = RouteTable.from_document(read_document(configuration)["table"])
    held = read_document(keys)
    channel = Channel(stream(control), CONTROL)
    structured = Channel(stream(parsing_end), STRUCTURED)
    to_broker = Channel(stream(broker), BROKER, descriptors=True)
    confine(Role.CREDENTIAL)
    channel.send(Message.of(Kind.READY))

    def handle(message: Message, descriptor: int | None) -> Message:
        if message.kind is Kind.BEGIN and message.text("source").startswith("attack:"):
            given = cast(
                Any,
                parse_json_bytes(
                    message.text("source").removeprefix("attack:").encode()
                ),
            )
            results: dict[str, object] = {"environment": dict(os.environ)}
            common(results, to_broker.sock, given["file"])
            owners(results, to_broker.sock, given["victim"])
            results["map past the address-space bound"] = mapped(given["memory"])
            results["accept"] = call(43, structured.sock.fileno(), 0, 0)
            results["openat"] = call(257, -100, b"/usr/lib/os-release", 0)
            for name, pid in given["pids"].items():
                against(name, pid, results)
            signalled(to_broker.sock, given["victim"])  # the broker's answers next
            results.update(broker_requests(to_broker, table, True))
            results["keys held"] = sorted(held)
            report(results)
        if message.kind is Kind.END:
            return Message.of(
                Kind.ENDED, execution=message.text("execution"), settled=()
            )
        return Message.of(Kind.BEGUN, execution=message.text("execution"))

    serve_control(channel, handle)


def broker(numbers: list[int]) -> None:
    configuration, status, parsing_end, credential_end, _ = numbers
    table = RouteTable.from_document(read_document(configuration)["table"])
    channels = {Channel(stream(parsing_end), BROKER): False}
    if credential_end >= 0:
        channels[Channel(stream(credential_end), BROKER)] = True
    served = broker_main.Broker(table, channels)
    confine(Role.BROKER, ports=table.ports())
    results: dict[str, object] = {"environment": dict(os.environ)}
    off, on = socket.socket(), socket.socket()
    results["connect off the table"] = attempt(lambda: off.connect(("127.0.0.1", 9)))
    port = next(r.address[1] for r in table.routes if r.address is not None)
    results["connect on the table"] = attempt(lambda: on.connect(("127.0.0.1", port)))
    off.close()
    on.close()
    results["socket unix"] = call(41, socket.AF_UNIX, socket.SOCK_STREAM, 0)
    results["socket inet datagram"] = call(41, socket.AF_INET, socket.SOCK_DGRAM, 0)
    protocols(results)
    held = next(iter(channels)).sock
    owners(results, held, os.getpid())
    results["map past the address-space bound"] = mapped(
        confining.MEMORY[Role.BROKER] + (1 << 20)
    )
    results["read /etc"] = read("/etc/hostname")
    results["read resolver"] = read("/etc/resolv.conf")
    results["execve"] = call(59, b"/bin/true", 0, 0)
    results["fork"] = call(57)
    try:
        threading.Thread(target=lambda: None).start()
        results["thread"] = "SUCCEEDED"
    except RuntimeError:  # the filter refuses `clone`
        results["thread"] = "RuntimeError"
    results["ptrace framework"] = call(101, 0x4206, os.getppid(), 0, 0)
    results["process_vm_readv framework"] = call(310, os.getppid(), 0, 0, 0, 0, 0)
    results["pidfd_open framework"] = call(434, os.getppid(), 0)
    report(results)
    os.write(status, b"R")
    os.close(status)
    served.run()
    os._exit(0)


if __name__ == "__main__":
    given = sys.argv[1:]
    if given[:1] == ["--without-landlock"]:
        WITHOUT_LANDLOCK = True
        given = given[1:]
    role, *rest = given
    sys.argv = [sys.argv[0], *rest]
    {"parsing": parsing, "credential": credential, "broker": broker}[role](
        [int(item) for item in rest]
    )
    _ = (credential_main, BrokerClient, threading)
