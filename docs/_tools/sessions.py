"""Replay Tutorial from fresh wheels. Use --update to refresh the published snippets."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Mapping
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory

if __package__:
    from .output_colours import (
        ANSI,
        Record,
        digest,
        is_transcript,
        load_manifest,
        record,
        write_manifest,
    )
else:
    from output_colours import (
        ANSI,
        Record,
        digest,
        is_transcript,
        load_manifest,
        record,
        write_manifest,
    )

ROOT = Path(__file__).resolve().parents[2]
SESSIONS = ROOT / "docs/tutorial/sessions"
OUTPUT = ROOT / "docs/_snippets/out"
RECORDING = (
    ROOT
    / "packages/awere-sdk/src/awere_sdk/_authoring/examples/model-bot"
    / "model-live.awere-run"
)
STAGES = tuple(range(13))
KEEP_DIGESTS = {"8-pull.txt", "10-inputs.txt", "10-trees.txt"}
RUN_ID = re.compile(r"\b\d{8}T\d{6}-[a-z0-9]{8}\b")
STARTED = re.compile(r"\b\d{4}-\d\d-\d\d \d\d:\d\d\b")
DIGEST = re.compile(r"sha256([:-])(?:[0-9a-f]{64}|[0-9a-f]{12})\b")
TEMP_PATH = re.compile(r"(?<= )/[^\s]+?/awere-sdk-check-[^/\s]+")
WALL_START = re.compile(r'("wall":\[)\d+')
WALL_END = re.compile(r'("wall":\["<time>",)\d+')
HOST_ROWS = re.compile(r"(?m)(?:^    host .+\n)+")
ELAPSED = re.compile(r"(\bpassed in |\bfailed in )\d+(?:\.\d+)?s")


class Unavailable(RuntimeError):
    """A stage whose documented prerequisite is absent."""


def command(
    args: list[str], cwd: Path, env: dict[str, str], *, timeout: int = 180
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=timeout,
        check=False,
    )


def user_image_store() -> Path:
    """Resolve the image store before isolating the other session caches."""
    if override := os.environ.get("AWERE_IMAGE_STORE"):
        return Path(override).absolute()
    cache = Path(os.environ.get("XDG_CACHE_HOME", ""))
    if not cache.is_absolute():
        cache = Path.home() / ".cache"
    return cache / "awere" / "images"


def locked_wheel_venv(
    venv: Path, environment: Mapping[str, str], *, uv: str = "uv"
) -> None:
    """Install locked runtime dependencies before installing the built wheels."""
    subprocess.run(
        [uv, "sync", "--frozen", "--no-dev", "--no-install-workspace"],
        cwd=ROOT,
        env={
            **environment,
            "UV_PYTHON": sys.executable,
            "UV_PROJECT_ENVIRONMENT": str(venv),
        },
        check=True,
        stdout=sys.stderr,
    )


def install_workspace_wheels(
    root: Path, environment: Mapping[str, str], *extra: str
) -> Path:
    """Build and install the workspace wheels and return the venv's bin directory."""
    wheels, venv = root / "wheels", root / "venv"
    subprocess.run(
        [
            "uv",
            "build",
            "--python",
            sys.executable,
            "--wheel",
            "--all-packages",
            "--out-dir",
            str(wheels),
        ],
        cwd=ROOT,
        env=environment,
        check=True,
        stdout=sys.stderr,
    )
    locked_wheel_venv(venv, environment)
    bin_dir = venv / "bin"
    subprocess.run(
        [
            "uv",
            "pip",
            "install",
            "--python",
            str(bin_dir / "python"),
            *map(str, sorted(wheels.glob("*.whl"))),
            *extra,
        ],
        cwd=ROOT,
        env=environment,
        check=True,
        stdout=sys.stderr,
    )
    return bin_dir


def wheel_environment(root: Path, *extra: str) -> dict[str, str]:
    """Build and install AWERE, the SDK and the verifier in a temporary venv."""
    # The recordings use no credentials. Forward only build and platform settings.
    keys = (
        "PATH",
        "HOME",
        "TMPDIR",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "UV_CACHE_DIR",
        "UV_OFFLINE",
        "UV_PYTHON_INSTALL_DIR",
        "UV_PYTHON_DOWNLOADS",
        "UV_LINK_MODE",
        "UV_SYSTEM_CERTS",
        "UV_DEFAULT_INDEX",
        "UV_INDEX",
        "UV_INDEX_URL",
        "AWERE_TUTORIAL_BACKEND",
    )
    env = {key: os.environ[key] for key in keys if key in os.environ}
    if "UV_CACHE_DIR" not in env:
        # Isolate application caches without hiding the caller's cached wheels.
        env["UV_CACHE_DIR"] = subprocess.check_output(
            ["uv", "cache", "dir"], cwd=ROOT, text=True
        ).strip()
    env.update(
        UV_PYTHON=sys.executable,
        LC_ALL="C.UTF-8",
        NO_COLOR="1",
        COLUMNS="80",
        PYTHONDONTWRITEBYTECODE="1",
        PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
        XDG_CACHE_HOME=str(root / "cache"),
        AWERE_IMAGE_STORE=str(user_image_store()),
    )
    bin_dir = install_workspace_wheels(root, env, *extra)
    env["PATH"] = os.pathsep.join((str(bin_dir), env.get("PATH", "")))
    env["AWERE_TUTORIAL_AWERE"] = str(bin_dir / "awere")
    return env


def normalize(output: str, root: Path, *, keep_digests: bool = False) -> str:
    output = output.replace(str(root), "/work")
    output = output.replace(str(user_image_store()), "<image-store>")
    output = output.removeprefix("already present: ")
    output = RUN_ID.sub("<run-id>", output)
    output = re.sub(
        r"(?m)^(would remove run .+) \(\d+ files, \d+ bytes\)$",
        r"\1 (<files> files, <bytes> bytes)",
        output,
    )
    output = STARTED.sub("<date and time> ", output)
    if not keep_digests:
        output = DIGEST.sub(r"sha256\1<digest>", output)
    output = ELAPSED.sub(r"\1<elapsed>s", output)
    output = TEMP_PATH.sub("/tmp/awere-sdk-check", output)
    output = WALL_START.sub(r'\1"<time>"', output)
    output = WALL_END.sub(r'\1"<time>"', output)
    output = HOST_ROWS.sub(
        lambda rows: "".join(sorted(rows[0].splitlines(keepends=True))), output
    )
    return output.rstrip() + "\n"


class Tutorial:
    """Keep the experiments and shell output for both Tutorial chains."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.env = wheel_environment(root, "pytest==9.1.1")
        self.env["AWERE_TUTORIAL_COLOURS"] = "1"
        self.env["AWERE_TUTORIAL_OUTPUT"] = str(root / "output")
        (root / "output").mkdir()
        self.completed: set[int] = set()
        self.l2_ready = False

    def require_l2(self) -> None:
        if self.l2_ready:
            return
        args = ["awere", "containment", "check", "--level", "L2"]
        if backend := self.env.get("AWERE_TUTORIAL_BACKEND"):
            args += ["--backend", backend]
        env = self.env | {"FORCE_COLOR": "1"}
        del env["NO_COLOR"]
        result = command(args, self.root, env, timeout=300)
        plain = ANSI.sub("", result.stdout)
        if result.returncode == 2 and "isolation_unavailable" in plain:
            raise Unavailable("L2 backend unavailable:\n" + plain.rstrip())
        if result.returncode:
            raise RuntimeError(plain)
        (self.root / "output/8-containment.txt").write_text(plain, encoding="utf-8")
        (self.root / "output/8-containment.ansi").write_text(
            result.stdout, encoding="utf-8"
        )
        self.l2_ready = True
        self.env["AWERE_TUTORIAL_L2_CHECKED"] = "1"

    def run(self, stage: int) -> dict[str, str]:
        if stage in (9, 10) and not RECORDING.is_file():
            raise FileNotFoundError(f"Tutorial model recording is missing: {RECORDING}")
        if stage in (8, 9, 10):
            self.require_l2()
        if 2 <= stage <= 4 or 7 <= stage <= 10:
            self.run(stage - 1)
        if stage not in self.completed:
            cwd = self.root
            if 2 <= stage <= 4:
                cwd /= "my-study"
            elif 7 <= stage <= 10:
                cwd /= "bot-study"
            result = command(
                ["bash", str(SESSIONS / f"{stage}.sh")],
                cwd,
                self.env,
                timeout=300 if stage >= 8 else 180,
            )
            if result.returncode:
                raise RuntimeError(
                    f"Tutorial {stage}: exited {result.returncode}\n{result.stdout}"
                )
            self.completed.add(stage)
        return {
            path.name: normalize(
                path.read_text(encoding="utf-8"),
                self.root,
                keep_digests=path.name in KEEP_DIGESTS,
            )
            for path in sorted((self.root / "output").glob(f"{stage}-*.txt"))
        }

    def colours(self, transcripts: dict[str, str]) -> dict[str, Record]:
        """Record styles after applying the same normalizations to both captures."""
        records = {}
        for name, plain in transcripts.items():
            if not is_transcript(name):
                continue
            raw = (self.root / "output" / name).with_suffix(".ansi")
            clean = partial(
                normalize, root=self.root, keep_digests=name in KEEP_DIGESTS
            )
            try:
                records[name] = (
                    record(plain, raw.read_text(encoding="utf-8"), clean)
                    if raw.is_file()
                    else (digest(plain), [])
                )
            except ValueError as error:
                raise ValueError(f"{name}: {error}") from error
        return records


def image_size(pull: str) -> str:
    """Count the compressed layers in the local manifest of the pinned image."""
    digest, _, _, _, unpacked, *_ = pull.split()
    if not re.fullmatch("sha256:[0-9a-f]{64}", digest):
        raise ValueError("Expected the pinned image digest")
    path = user_image_store() / ("rootfs-" + digest.replace(":", "-"))
    manifest = json.loads((path / "manifest.json").read_text())
    size = sum(layer["size"] for layer in manifest["layers"])
    return f"Python image · {size / 1e6:.1f} MB download, {int(unpacked) / 1e6:.0f} MB unpacked"


def updates(stage: int, transcripts: dict[str, str], *, update: bool) -> bool:
    drift = False
    if stage == 8 and update:
        page = SESSIONS.parent / "run-in-a-sandbox.md"
        size = image_size(transcripts["8-pull.txt"])
        page.write_text(
            re.sub(
                r"^download: .*",
                f"download: {size}",
                page.read_text(),
                count=1,
                flags=re.M,
            )
        )
    for name, actual in transcripts.items():
        path = OUTPUT / name
        if update:
            path.write_text(actual, encoding="utf-8")
        elif not path.is_file() or path.read_text(encoding="utf-8") != actual:
            print(f"Tutorial output drift: {path.relative_to(ROOT)}", file=sys.stderr)
            drift = True
    for path in OUTPUT.glob(f"{stage}-*.txt"):
        if path.name not in transcripts:
            if update:
                path.unlink()
            else:
                print(
                    f"Obsolete Tutorial output: {path.relative_to(ROOT)}",
                    file=sys.stderr,
                )
                drift = True
    return drift


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog=(
            "L2 reuses the user's image store. Set AWERE_IMAGE_STORE to override"
            " the default of $XDG_CACHE_HOME/awere/images or ~/.cache/awere/images."
        ),
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--update", action="store_true", help="refresh transcripts and colours"
    )
    mode.add_argument(
        "--update-colours",
        action="store_true",
        help="refresh colours for matching transcripts",
    )
    parser.add_argument("--stage", type=int, choices=STAGES, action="append")
    args = parser.parse_args()
    drift = False
    manifest = load_manifest(OUTPUT)
    original = manifest.copy()
    with TemporaryDirectory(prefix="tutorial-") as directory:
        tutorial = Tutorial(Path(directory))
        for stage in args.stage or STAGES:
            try:
                transcripts = tutorial.run(stage)
            except Unavailable as error:
                print(f"Tutorial {stage}: {error}", file=sys.stderr)
                if args.stage:
                    drift = True
            else:
                colours = tutorial.colours(transcripts)
                text_drift = updates(stage, transcripts, update=args.update)
                drift |= text_drift
                key = str(stage)
                if (args.update or args.update_colours) and not text_drift:
                    if colours:
                        manifest[key] = colours
                    else:
                        manifest.pop(key, None)
                elif colours != manifest.get(key, {}):
                    print(f"Tutorial {stage}: output colour drift", file=sys.stderr)
                    drift = True
    if original != manifest:
        write_manifest(OUTPUT, manifest)
    return int(drift)


if __name__ == "__main__":
    raise SystemExit(main())
