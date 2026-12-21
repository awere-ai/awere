"""The stage and the frame of an Apptainer sandbox (Architecture §7, Sandbox backends and stage).

The stage (`stage/stage.c`, built by `tools/build_stage.sh`) is a static program with no
libc that runs first inside the sandbox: it sets the limits, loads the filter and
replaces itself with the host. It is shipped built, because a machine that runs a sandbox
need not have a compiler, and its digest is part of the probe suite.

The frame is a directory made once, beside the image store, and named by the stage's
digest. Nothing of a run is written into it: it is bound read-only.
- `awere` goes at `/awere`: the stage and the empty mount points of the fixed layout, so
  that no bind depends on what the backend's session layer can create under a read-only
  root, and whatever an image holds under `/awere` is hidden, as with bubblewrap.
- `empty` goes over `/sys` and the resolver paths. With `--nv` it also covers `/dev/dri`,
  and `nofile` covers the persistence socket and each ungranted GPU's device.
- `trial` is the root of the availability trial.
"""

from __future__ import annotations

import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

from awere.base.digest import sha256_text
from awere.image.store import store_path

PROGRAM = Path(__file__).with_name("stage") / "stage.elf"
STAGE_PATH = "/awere/stage"
STAGE_TRIAL = 64
"""The status of the stage with no arguments."""
_MOUNT_POINTS = ("code", "work", "run")
_TRIAL_POINTS = ("proc", "dev", "tmp", "sys", "awere")


def program_bytes() -> bytes:
    return PROGRAM.read_bytes()


def digest() -> str:
    return sha256_text(program_bytes())


@dataclass(frozen=True)
class Frame:
    path: Path

    @property
    def awere(self) -> str:
        return str(self.path / "awere")

    @property
    def empty(self) -> str:
        return str(self.path / "empty")

    @property
    def nofile(self) -> str:
        return str(self.path / "nofile")

    @property
    def trial(self) -> str:
        return str(self.path / "trial")


def _build(target: Path) -> None:
    awere = target / "awere"
    for point in _MOUNT_POINTS:
        (awere / point).mkdir(parents=True)
    (target / "empty").mkdir()
    (target / "nofile").touch()
    for point in _TRIAL_POINTS:
        (target / "trial" / point).mkdir(parents=True)
    program = awere / "stage"
    program.write_bytes(program_bytes())
    program.chmod(0o755)


def frame() -> Frame:
    """The frame, made on first use.

    Raises:
        OSError: it cannot be made here.
    """
    cache = store_path().with_name("sandbox-frame")
    place = cache / digest().removeprefix("sha256:")[:16]
    if place.is_dir():
        return Frame(place)
    cache.mkdir(parents=True, exist_ok=True)
    building = Path(tempfile.mkdtemp(prefix=".building-", dir=cache))
    try:
        building.chmod(0o755)
        _build(building)
        building.rename(place)
    except OSError:
        shutil.rmtree(building, ignore_errors=True)
        if not place.is_dir():  # or another process made it first
            raise
    return Frame(place)
