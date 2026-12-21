"""The example builds a reproducible, importable OCI layout from local files."""

from __future__ import annotations

import json
import os
import platform
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "examples/images/build_python_image.py"
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        (platform.system(), platform.machine()) != ("Linux", "x86_64"),
        reason="the example builds a Linux x86-64 runtime",
    ),
]


def test_the_image_builder_resolves_the_interpreters_libraries_offline(
    tmp_path: Path,
) -> None:
    python = tmp_path / "python"
    stdlib = python / "lib/python3.12"
    stdlib.mkdir(parents=True)
    native = stdlib / "extension.so"
    native.write_bytes(b"\x7fELF")
    bundled = python / "lib/libbundled.so"
    bundled.write_bytes(b"\x7fELF")
    (stdlib / "cache.pyc").write_bytes(b"not part of the layer")
    (python / "bin").mkdir()
    interpreter = python / "bin/python3.12"
    interpreter.write_bytes(b"\x7fELF")
    interpreter.chmod(0o755)
    archive = tmp_path / "python.tar.gz"
    with tarfile.open(archive, "w:gz") as bundle:
        bundle.add(python, arcname="python")

    busybox = tmp_path / "busybox"
    busybox.write_bytes(b"\x7fELF")
    library = tmp_path / "libfixture.so"
    ldd = tmp_path / "ldd"
    ldd.write_text(
        "#!/bin/sh\n"
        'case "$1" in\n'
        '  */busybox) echo "statically linked" ;;\n'
        "  */extension.so)\n"
        # Model the extension's dependency on a library found through the
        # interpreter's $ORIGIN/../lib search path when Python loads it.
        '    case "$LD_LIBRARY_PATH" in\n'
        "      */opt/python/lib)\n"
        '        test -f "$LD_LIBRARY_PATH/libbundled.so" || exit 1\n'
        '        echo "libbundled.so => $LD_LIBRARY_PATH/libbundled.so (0x2)" ;;\n'
        '      *) echo "libbundled.so => not found" ;;\n'
        "    esac\n"
        '    if [ -f "$0.fixture" ]; then\n'
        f'      echo "libfixture.so => {library} (0x1)"\n'
        "    else\n"
        '      echo "libfixture.so => not found"\n'
        "    fi ;;\n"
        '  *) echo "statically linked" ;;\n'
        "esac\n"
    )
    ldd.chmod(0o755)
    environment = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"}

    def build(layout: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                str(archive),
                str(layout),
                "--busybox",
                str(busybox),
            ],
            capture_output=True,
            text=True,
            env=environment,
            timeout=60,
        )

    first = tmp_path / "first"
    missing = build(first)
    assert missing.returncode == 1
    assert (
        "extension.so:" in missing.stderr
        and "libfixture.so => not found" in missing.stderr
    )
    assert "libbundled.so => not found" not in missing.stderr
    assert not first.exists()

    (tmp_path / "ldd.fixture").touch()
    library.write_bytes(b"library bytes")
    library.chmod(0o755)
    good = build(first)
    second = build(tmp_path / "second")
    assert good.returncode == second.returncode == 0, good.stderr + second.stderr
    digest = good.stdout.strip()
    assert digest.startswith("sha256:") and second.stdout == good.stdout
    blobs = first / "blobs/sha256"
    manifest = json.loads((blobs / digest.split(":")[1]).read_bytes())
    layer = blobs / manifest["layers"][0]["digest"].split(":")[1]
    with tarfile.open(layer) as bundle:
        assert bundle.getmember("./bin/sh").linkname == "busybox"
        assert bundle.getmember("./tmp").mode == 0o1777
        assert bundle.getmember(f".{library}").mode == 0o755
        assert bundle.getmember("./opt/python/lib/libbundled.so").isfile()
        assert "./opt/python/lib/python3.12/cache.pyc" not in bundle.getnames()
    imported = subprocess.run(
        [sys.executable, "-m", "awere", "install", str(first), "--json"],
        env={**os.environ, "AWERE_IMAGE_STORE": str(tmp_path / "images")},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert imported.returncode == 0, imported.stderr + imported.stdout
    assert digest in imported.stdout
