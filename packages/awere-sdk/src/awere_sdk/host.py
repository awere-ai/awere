"""The Python host program (SDK main): `python3 -m awere_sdk.host BOOTSTRAP`.

The generated launcher starts this file without site hooks or a bundle import path.
It reads the bootstrap file (S5 5.2.2) and protects the inherited connection before
enabling the hooks and import path. It loads the component class through the entry
name (inside the bundle), derives its declarations, connects with the
inherited socket, restates the declarations in `hello`, receives `credentials` and
serves the lifecycle calls until `close`. It exits 0 after a clean close, 2 when it
cannot start (bootstrap or component), 3 when the framework refuses the hello and 1
when the connection fails. After a refusal or a failed connection it leaves at once,
without waiting for component code that is still running.
"""

# ruff: noqa: E402 -- establish the trusted SDK package before its imports.
from __future__ import annotations

import asyncio
import importlib.util
import os
import site
import socket
import sys
from pathlib import Path

# When invoked by awere-host, only the standard library and this SDK may
# participate in bootstrap. Do not expose the rest of the bundle to imports.
_launched = __name__ == "__main__" and not __package__
if _launched:
    _spec = importlib.util.spec_from_file_location(
        "awere_sdk", Path(__file__).with_name("__init__.py")
    )
    assert _spec is not None and _spec.loader is not None
    _sdk = importlib.util.module_from_spec(_spec)
    sys.modules["awere_sdk"] = _sdk
    _spec.loader.exec_module(_sdk)

from awere_sdk._engine import Engine
from awere_sdk._handler import SdkHandler
from awere_sdk._launch.bootstrap import Bootstrap, BootstrapError, parse_bootstrap
from awere_sdk._load import ComponentLoadError, Loaded, load_component
from awere_sdk._manifest import FEATURES, declarations, duration_source_of
from awere_sdk._protocol.connection import open_socket_streams
from awere_sdk._protocol.constants import MAJOR, MAX_OBJECT_BYTES, SUPPORTED_MINOR_MAX
from awere_sdk._protocol.errors import ProtocolError, ProtocolRefused
from awere_sdk._protocol.filestore import FileObjectBackend
from awere_sdk._protocol.handshake import HostProfile
from awere_sdk._protocol.host import HostConnection
from awere_sdk._version import __version__
from awere_sdk._wire import host_protocol_1 as wire


def _implementation() -> wire.Implementation:
    return wire.Implementation(name="awere-python-sdk", version=__version__)


def profile_for(loaded: Loaded, bootstrap: Bootstrap) -> HostProfile:
    return HostProfile(
        instance=bootstrap.instance,
        implementation=_implementation(),
        declarations=declarations(type(loaded.component), bootstrap.timebase),
        versions={MAJOR: (0, SUPPORTED_MINOR_MAX)},
        features=frozenset(FEATURES)
        | (
            {"measured"}
            if duration_source_of(type(loaded.component)) == "measured"
            else set()
        ),
        frame_limit=bootstrap.frame_limit,
        # The host keeps objects as files (`FileObjectBackend`), so it takes every
        # object the framework may send: the protocol's largest (S5 5.10.1).
        max_object_size=MAX_OBJECT_BYTES,
    )


async def _connect(
    bootstrap: Bootstrap,
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    connection = bootstrap.connection
    if connection.kind == "fd":
        assert connection.fd is not None
        # The inherited descriptor must not pass on to the component's own children.
        os.set_inheritable(connection.fd, False)
        return await open_socket_streams(socket.socket(fileno=connection.fd))
    assert connection.path is not None
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.connect(connection.path)
    return await open_socket_streams(sock)


async def serve(loaded: Loaded, bootstrap: Bootstrap) -> int:
    """Serve the lifecycle calls; the objects are files in a private directory that
    is removed when the host ends."""
    objects = FileObjectBackend()
    try:
        return await _serve(loaded, bootstrap, objects)
    finally:
        objects.close()


async def _serve(
    loaded: Loaded, bootstrap: Bootstrap, objects: FileObjectBackend
) -> int:
    reader, writer = await _connect(bootstrap)
    profile = profile_for(loaded, bootstrap)
    connection = HostConnection(reader, writer, profile, objects)
    engine = Engine(
        loaded.component,
        bootstrap.instance,
        features=profile.features,
        objects=objects,
        bundle=loaded.root,
    )
    try:
        welcome = await connection.handshake()
        engine.features = welcome.features
        await connection.serve(SdkHandler(engine))
    except ProtocolRefused as refused:
        print(
            f"awere host: the framework refused the connection: {refused}",
            file=sys.stderr,
        )
        return 3
    except ProtocolError as error:
        print(f"awere host: {error}", file=sys.stderr)
        return 1
    if connection.failure is not None:
        # A connection the framework closed (it ends the host) says nothing about the
        # component; the framework stores standard error as diagnostics, so the
        # host writes only what it found itself.
        if connection.failure.class_ != "host_lost":
            print(f"awere host: {connection.failure.message}", file=sys.stderr)
        return 1
    return 0


async def _serve_and_leave(loaded: Loaded, bootstrap: Bootstrap) -> int:
    """Serve; after anything but a clean close, leave the process at once.

    The component's code runs in a worker thread and may still be there when the
    connection is over: waiting for a receipt that will not come, or in its own work.
    A normal exit waits for that thread, and the host must be gone within the
    framework's grace period (S5 5.13). By now the host has sent what it had to say and
    removed its objects, so nothing of its own is lost.
    """
    status = await serve(loaded, bootstrap)
    if status != 0:
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.flush()
            except (OSError, ValueError):
                pass
        os._exit(status)
    return status


def main(argv: list[str] | None = None) -> int:
    path = sys.argv.pop(1) if _launched else ""
    arguments = sys.argv[1:] if argv is None else argv
    # The host never writes byte-code next to the code it loads: a package that was
    # verified at launch stays exactly what it was.
    sys.dont_write_bytecode = True
    if len(arguments) != 1:
        print("usage: python -m awere_sdk.host BOOTSTRAP", file=sys.stderr)
        return 2
    try:
        data = (
            sys.stdin.buffer.read()
            if arguments[0] == "-"
            else Path(arguments[0]).read_bytes()
        )
        bootstrap = parse_bootstrap(data)
        if bootstrap.connection.fd is not None:
            os.set_inheritable(bootstrap.connection.fd, False)
        if _launched:
            bundle = str(Path(__file__).resolve().parents[1])
            os.environ["PYTHONPATH"] = bundle + (os.pathsep + path if path else "")
            sys.path[:0] = [bundle, *(path.split(os.pathsep) if path else [])]
            site.main()
        loaded = load_component(bootstrap.entry, bundle=Path(bootstrap.bundle))
    except (BootstrapError, ComponentLoadError, OSError) as error:
        print(f"awere host: {error}", file=sys.stderr)
        fix = getattr(error, "fix", None)
        if fix:
            print(fix, file=sys.stderr)
        return 2
    return asyncio.run(_serve_and_leave(loaded, bootstrap))


if __name__ == "__main__":
    raise SystemExit(main())
