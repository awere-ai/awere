"""Keeps files in snapshot directories, and reports what it finds, through an SDK host."""

import json
import os
import socket
import subprocess
import sys
import time
from dataclasses import dataclass, field

import awere_sdk as sdk

WORKSPACE = "workspace"
SWAPPER = """
import os, sys
path = sys.argv[1]
while True:
    with open(path, "w") as stream:
        stream.write("x")
    os.unlink(path)
    os.mkfifo(path)
    os.unlink(path)
"""
BUSY_BYTES = 1 << 26
WRITER = f"""
import sys
stream = open(sys.argv[1], "wb", buffering=0)
stream.write(bytes({BUSY_BYTES}))
while True:
    stream.write(b"x")
"""


os.umask(0o022)  # the modes of the files that the tests expect


@sdk.schema(id="example.config", version="1.0")
class Config(sdk.Struct):
    name: str = "agent"
    """What to do at the first tick: `writer`, `swapper` or `inward`, which
    leaves out the outward link; `sparse`: a file that reads as 17 GiB; or `crash`: end the host at the third tick, unless it
    was restored."""


@dataclass
class State:
    ticks: int = 0
    log: list[str] = field(default_factory=list)


def tree(root: str) -> dict[str, object]:
    """What is below `root`, with what can be read of it."""
    found: dict[str, object] = {}
    for directory, inner, names in os.walk(root):
        for name in [*inner, *names]:
            path = os.path.join(directory, name)
            info = os.lstat(path)
            relative = os.path.relpath(path, root)
            if os.path.islink(path):
                found[relative] = ["link", os.readlink(path)]
            elif os.path.isdir(path):
                found[relative] = ["directory", oct(info.st_mode & 0o7777)]
            elif name in ("busy", "sparse"):
                found[relative] = ["file"]
            elif os.path.isfile(path):
                with open(path) as stream:
                    found[relative] = [
                        "file",
                        oct(info.st_mode & 0o7777),
                        stream.read(),
                    ]
            else:
                found[relative] = ["other", oct(info.st_mode & 0o7777)]
    return found


class Keeper(sdk.Component[Config, State]):
    deterministic = True
    snapshot_directories = (WORKSPACE, "deep/agent-home")
    tick = sdk.Timer()
    restored = False

    def initialize(self, ctx: sdk.Context, config: Config) -> State:
        ctx.set_timer(self.tick, after=1)
        return State()

    def restore(
        self, ctx: sdk.Context, config: Config, state: State, *, previous: Config
    ) -> State:
        # The framework's files are in place before this call.
        with open(os.path.join(ctx.scratch, WORKSPACE, "counter")) as stream:
            state.log.append(f"restored at {stream.read()}")
        self.restored = True
        return state

    @tick.handler
    def on_tick(self, ctx, event) -> None:
        state = self.state
        state.ticks += 1
        if self.config.name == "crash" and state.ticks == 3 and not self.restored:
            os._exit(9)
        scratch = str(ctx.scratch)
        workspace = os.path.join(scratch, WORKSPACE)
        home = os.path.join(scratch, "deep", "agent-home")
        os.makedirs(workspace, exist_ok=True)
        os.makedirs(os.path.join(workspace, "sub"), exist_ok=True)
        os.chmod(os.path.join(workspace, "sub"), 0o755)
        os.makedirs(home, exist_ok=True)
        with open(os.path.join(workspace, "counter"), "w") as stream:
            stream.write(str(state.ticks))
        with open(os.path.join(home, "profile"), "a") as stream:
            stream.write(f"tick {state.ticks}\n")
        not_kept = os.path.exists(os.path.join(scratch, "not-kept"))
        with open(os.path.join(scratch, "not-kept"), "w") as stream:
            stream.write(str(state.ticks))
        if state.ticks == 1:
            self._first(workspace)
        ctx.evidence(
            {
                "report": json.dumps(
                    {
                        "ticks": state.ticks,
                        "log": state.log,
                        "workspace": tree(workspace),
                        "home": tree(home),
                        "not_kept_before": not_kept,
                    }
                )
            }
        )
        ctx.set_timer(self.tick, after=1)

    def _first(self, workspace: str) -> None:
        with open(os.path.join(workspace, "run.sh"), "w") as stream:
            stream.write("#!/bin/sh\n")
        os.chmod(os.path.join(workspace, "run.sh"), 0o755)
        os.mkfifo(os.path.join(workspace, "pipe"), 0o640)
        os.chmod(os.path.join(workspace, "pipe"), 0o640)
        os.symlink("counter", os.path.join(workspace, "inward"))
        # A name that is not UTF-8 is kept, and a socket is recorded but not recreated.
        with open(os.fsencode(workspace) + b"/caf\xe9", "w") as stream:
            stream.write("latin-1")
        bound = socket.socket(socket.AF_UNIX)
        here = os.getcwd()
        os.chdir(workspace)  # a socket's path is short; a long scratch path is not
        bound.bind("listening")
        os.chdir(here)
        self.kept_open = bound
        plant = self.config.name
        if plant not in ("inward", "crash"):
            os.symlink("/usr/bin/python3", os.path.join(workspace, "outward"))
        if plant == "sparse":
            # Reads as 17 GiB and holds no block: past the default limit of a capture.
            with open(os.path.join(workspace, "sparse"), "wb") as stream:
                stream.truncate(17 << 30)
        elif plant == "swapper":
            subprocess.Popen(
                [sys.executable, "-c", SWAPPER, os.path.join(workspace, "swapped")],
                start_new_session=True,
            )
        elif plant == "writer":
            subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    WRITER,
                    os.path.join(workspace, "busy"),
                ],
                start_new_session=True,
            )
            # Large enough that a read takes far longer than the writer's next write.
            busy = os.path.join(workspace, "busy")
            while not os.path.exists(busy) or os.path.getsize(busy) < BUSY_BYTES:
                time.sleep(0.01)
