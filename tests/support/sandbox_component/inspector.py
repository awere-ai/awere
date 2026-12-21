"""Reports what a sandbox looks like from inside, as evidence, through an SDK host."""

import ctypes
import errno
import json
import os
import socket
import subprocess
from dataclasses import dataclass, field

import awere_sdk as sdk


@sdk.schema(id="example.config", version="1.0")
class Config(sdk.Struct):
    name: str = "agent"


def _write(path: str) -> str:
    try:
        with open(path, "w") as stream:
            stream.write("x")
    except OSError as error:
        return errno.errorcode[error.errno or 0]
    return "written"


def _socket(family: int, kind: int, protocol: int = 0) -> str:
    try:
        socket.socket(family, kind, protocol).close()
    except OSError as error:
        return errno.errorcode[error.errno or 0]
    return "made"


def _call(number: int, *arguments: int) -> str:
    libc = ctypes.CDLL(None, use_errno=True)
    result = libc.syscall(number, *arguments)
    return "ok" if result == 0 else errno.errorcode[ctypes.get_errno()]


def _connect(address: tuple[str, int]) -> str:
    try:
        socket.create_connection(address, timeout=2).close()
    except OSError as error:
        return errno.errorcode[error.errno or 0]
    return "connected"


def report(scratch: str) -> dict:
    connection = sorted(
        int(name) for name in os.listdir("/proc/self/fd") if int(name) > 2
    )
    links = {
        str(name): os.readlink(f"/proc/self/fd/{name}")
        for name in connection
        if os.path.exists(f"/proc/self/fd/{name}")
    }
    child = subprocess.run(
        ["/bin/ls", "/proc/self/fd"], capture_output=True, text=True, close_fds=True
    ).stdout.split()
    # A child that keeps every descriptor it is given: the SDK marked the host connection
    # close-on-exec, so it is not given that one (S5 5.2.1; the probes of S9 9.16.1).
    inheriting = subprocess.run(
        ["/bin/ls", "/proc/self/fd"], capture_output=True, text=True, close_fds=False
    ).stdout.split()
    limits = open("/proc/self/limits").read().splitlines()
    return {
        "scratch": scratch,
        "cwd": os.getcwd(),
        "home": os.environ.get("HOME"),
        "tmpdir": os.environ.get("TMPDIR"),
        "path": os.environ.get("PATH"),
        "image_variable": os.environ.get("IMAGE_VARIABLE"),
        "environment": sorted(os.environ),
        "descriptors": links,
        "child_descriptors": child,
        "inheriting_child_descriptors": inheriting,
        "listing": sorted(os.listdir("/awere")) if os.path.isdir("/awere") else [],
        "first_tick_here": not os.path.exists(os.path.join(scratch, "note")),
        "writes": {
            path: _write(path)
            for path in (
                "/awere/work/note",
                "/awere/work/.tmp/note",
                "/awere/run/staging/note",
                "/tmp/note",
                "/awere/code/note",
                "/awere/run/note",
                "/awere/note",
                "/etc/note",
                "/note",
            )
        },
        "sockets": {
            "unix": _socket(socket.AF_UNIX, socket.SOCK_STREAM),
            "inet": _socket(socket.AF_INET, socket.SOCK_STREAM),
            "packet": _socket(socket.AF_PACKET, socket.SOCK_RAW),
            # Some CPython builds leave the name out; the number is the kernel's.
            "vsock": _socket(getattr(socket, "AF_VSOCK", 40), socket.SOCK_STREAM),
            "netlink_route": _socket(socket.AF_NETLINK, socket.SOCK_RAW, 0),
            "netlink_audit": _socket(socket.AF_NETLINK, socket.SOCK_RAW, 9),
        },
        "calls": {
            "unshare": _call(272, 0x10000000),
            "umount2": _call(166, 0, 0),
            "keyctl": _call(250, 0, 0),
            "bpf": _call(321, 0, 0, 0),
            "io_uring_setup": _call(425, 1, 0),
            "clone3": _call(435, 0, 0),
        },
        "connect": _connect(("1.1.1.1", 53)),
        "limits": [line for line in limits if "processes" in line or "core" in line],
        "uid": os.getuid(),
        "pid": os.getpid(),
    }


@dataclass
class State:
    name: str
    ticks: list[int] = field(default_factory=list)


IMAGE = "sha256:" + "0" * 64
"""Replaced by the digest of the test's image before the component is packed."""


class Inspector(sdk.Component[Config, State]):
    deterministic = True
    image = sdk.Image(IMAGE)

    tick = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Config) -> State:
        ctx.set_timer(self.tick, after=1)
        return State(name=config.name)

    def restore(
        self, ctx: sdk.Context, config: Config, state: State, *, previous: Config
    ) -> State:
        return state

    @tick.handler
    def on_tick(self, ctx, event) -> None:
        self.state.ticks.append(len(self.state.ticks))
        ctx.evidence(
            {
                "ticks": len(self.state.ticks),
                "report": json.dumps(report(str(ctx.scratch))),
            }
        )
        ctx.set_timer(self.tick, after=1)
