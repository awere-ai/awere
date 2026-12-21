"""The host marks its inherited connection close-on-exec."""

from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys

from awere_sdk._launch.bootstrap import Connection
from awere_sdk.host import _connect


def test_child_does_not_hold_inherited_connection() -> None:
    async def run() -> int:
        theirs, mine = socket.socketpair()
        fd = os.dup(mine.fileno())
        os.set_inheritable(fd, True)

        class _B:
            connection = Connection(kind="fd", fd=fd)

        _, writer = await _connect(_B())  # type: ignore[arg-type]
        try:
            code = (
                f"import os, sys\n"
                f"try:\n os.fstat({fd})\nexcept OSError:\n sys.exit(0)\nsys.exit(1)"
            )
            return subprocess.run(
                [sys.executable, "-c", code], close_fds=False
            ).returncode
        finally:
            writer.close()
            theirs.close()
            mine.close()

    assert asyncio.run(run()) == 0


def test_bootstrap_fd_is_noninheritable_before_loading_component(
    tmp_path, monkeypatch
) -> None:
    from awere_sdk import host
    from awere_sdk._launch.bootstrap import Bootstrap, write_bootstrap

    fd = os.open(os.devnull, os.O_RDONLY)
    try:
        os.set_inheritable(fd, True)
        bootstrap = Bootstrap(
            1,
            0,
            0,
            Connection("fd", fd=fd),
            1 << 20,
            "a",
            "module:Component",
            1,
            str(tmp_path),
        )
        path = tmp_path / "bootstrap"
        write_bootstrap(path, bootstrap)
        inheritable_at_load = []

        def load(entry, *, bundle):
            inheritable_at_load.append(os.get_inheritable(fd))
            raise host.ComponentLoadError("stop after loading")

        monkeypatch.setattr(host, "load_component", load)
        assert host.main([str(path)]) == 2
        assert inheritable_at_load == [False]
    finally:
        os.close(fd)


def test_generated_launcher_protects_descriptor_before_startup_hook(tmp_path):
    from awere_sdk._authoring.cli import write_probe
    from awere_sdk._launch.bootstrap import Bootstrap, write_bootstrap

    bundle = write_probe(tmp_path / "bundle")
    marker = tmp_path / "observed"
    path = tmp_path / "bootstrap"
    with open(os.devnull) as stream:
        fd = stream.fileno()
        write_bootstrap(
            path,
            Bootstrap(
                1,
                0,
                0,
                Connection("fd", fd=fd),
                1 << 20,
                "a",
                "missing:Component",
                1,
                str(bundle),
            ),
        )
        (bundle / "sitecustomize.py").write_text(
            f"import os\nwith open({str(marker)!r},'w') as f: f.write(str(os.get_inheritable({fd})))\n"
        )
        result = subprocess.run(
            [bundle / "awere-host", path], pass_fds=(fd,), capture_output=True
        )
        assert result.returncode == 2, result.stderr
        assert marker.read_text() == "False"
