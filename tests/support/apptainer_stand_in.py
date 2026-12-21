"""A stand-in for `apptainer` on a machine without it: bubblewrap under Apptainer's
command line, so that a test exercises everything of the backend but Apptainer itself.

It reads the options of the measured command and makes what they make on an Apptainer host: every
namespace, a read-only root, the host's `/sys` with its submounts, which a bind over it
covers and does not remove from the mount table, the
variables that `--containall` leaves, and no filter, no limits, no new session. Unlike
Apptainer it does not stop a nested user namespace, so the stage's filter is what does.
With no argument after `--version` it reports a version; any other option is an error, as
a wrong command would be.
"""

from __future__ import annotations

import os
import re
import shutil
import socket
import sys
import tempfile

FLAGS = {"--userns", "--containall", "--no-privs", "--net", "--nv"}
VALUES = {"--network", "--bind", "--env"}
DAEMON = "/var/run/nvidia-persistenced/socket"


def gpu_binds(targets: list[str]) -> list[str]:
    """Two harmless device nodes, a display directory and a socket. Only the
    ones left uncovered need to be created in bubblewrap's private /dev and root."""
    binds = ["--ro-bind", "/usr/bin/true", "/opt/graphics/board.conf"]
    for path in ("/dev/nvidia0", "/dev/nvidia1"):
        if path not in targets:
            binds += ["--dev-bind", "/dev/null", path]
    if "/dev/dri" not in targets:
        binds += ["--dev-bind", "/dev/null", "/dev/dri/card0"]
    if DAEMON not in targets:
        # Keep the socket name short. The probe driver removes the working directory.
        name = os.path.join(tempfile.mkdtemp(dir="."), "socket")
        with socket.socket(socket.AF_UNIX) as daemon:
            daemon.bind(os.path.relpath(name))
        binds += ["--ro-bind", os.path.abspath(name), DAEMON]
    return binds


def main() -> None:
    arguments = sys.argv[1:]
    if arguments == ["--version"]:
        print("apptainer version 0.0-stand-in")
        return
    if arguments == ["buildcfg"]:
        print(f"APPTAINER_CONFDIR={os.path.dirname(__file__)}")
        return
    if arguments[0] != "exec":
        sys.exit(f"stand-in: {arguments[0]} is not a command")
    position = 1
    binds: list[str] = []
    environment = ["APPTAINER_CONTAINER", "/host/path/to/root", "LANG", "C"]
    while arguments[position].startswith("-"):
        option = arguments[position]
        position += 1
        if option in FLAGS:
            continue
        if option not in VALUES:
            sys.exit(f"stand-in: unknown option {option}")
        value = arguments[position]
        position += 1
        if option == "--bind":
            source, target, *mode = value.split(":")
            binds += ["--ro-bind" if mode == ["ro"] else "--bind", source, target]
        if option == "--env":
            name, _, text = value.partition("=")
            environment += [name, text]
    root, *program = arguments[position:]
    targets = binds[2::3]
    if "--nv" in arguments[:position]:
        binds += gpu_binds(targets)
    else:
        for target in targets:
            if (
                target in ("/dev/dri", DAEMON)
                or re.fullmatch(r"/dev/nvidia[0-9]+", target)
            ) and not os.path.exists(root + target):
                sys.exit(f"stand-in: destination {target} does not exist without --nv")
    # Apptainer makes other bind targets that the image lacks. Give bwrap a private directory
    # tree for that setup, then remount it read-only before starting the stage.
    # The caller runs in an attempt or probe directory that it removes after launch.
    missing = any(
        not os.path.exists(root + binds[index + 2]) for index in range(0, len(binds), 3)
    )
    if missing:
        underlay = tempfile.mkdtemp(prefix="apptainer-root-", dir=os.getcwd())
        shutil.copytree(
            root, underlay, symlinks=True, copy_function=os.link, dirs_exist_ok=True
        )
        root_mount = ["--bind", underlay, "/"]
    else:
        root_mount = ["--ro-bind", root, "/"]
    command = [
        shutil.which("bwrap") or "bwrap",
        "--clearenv",
        "--unshare-user",
        "--unshare-pid",
        "--unshare-ipc",
        "--unshare-uts",
        "--unshare-cgroup",
        "--unshare-net",
        "--die-with-parent",
        "--cap-drop",
        "ALL",
        *root_mount,
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
    ]
    command += ["--ro-bind", "/sys", "/sys", *binds]
    if missing:
        command += ["--remount-ro", "/"]
    for index in range(0, len(environment), 2):
        command += ["--setenv", environment[index], environment[index + 1]]
    os.execv(command[0], [*command, *program])


if __name__ == "__main__":
    main()
