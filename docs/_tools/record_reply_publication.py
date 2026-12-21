"""Prepare and publish the files derived from a new Tutorial model recording."""

from __future__ import annotations

import argparse
import fcntl
import os
import shutil
import signal
import subprocess
import sys
from collections.abc import Mapping
from contextlib import ExitStack
from pathlib import Path
from tempfile import mkdtemp

from .output_colours import MANIFEST, coloured_outputs
from .sessions import OUTPUT, RECORDING, ROOT, normalize


def publish(files: Mapping[Path, Path | None]) -> None:
    """Prepare replacements and backups beside their destinations before writing any file."""
    with ExitStack() as cleanup:
        prepared: dict[Path, tuple[Path | None, Path | None]] = {}
        for destination, source in files.items():
            if destination.is_symlink() or (
                destination.exists() and not destination.is_file()
            ):
                raise ValueError(f"expected a regular file at {destination}")
            temporary = Path(mkdtemp(prefix=".model-live-", dir=destination.parent))
            cleanup.callback(shutil.rmtree, temporary)
            backup = temporary / "original" if destination.exists() else None
            replacement = temporary / "updated" if source is not None else None
            if backup is not None:
                shutil.copy2(destination, backup)
            if source is not None and replacement is not None:
                shutil.copy2(source, replacement)
            prepared[destination] = (backup, replacement)

        changed: list[Path] = []
        try:
            for destination, (_, replacement) in prepared.items():
                changed.append(destination)
                if replacement is None:
                    destination.unlink()
                else:
                    replacement.replace(destination)
        except BaseException as error:
            failures = [error]
            for destination in reversed(changed):
                backup, replacement = prepared[destination]
                try:
                    if replacement is not None and replacement.exists():
                        continue
                    if replacement is None and destination.exists():
                        continue
                    if backup is None:
                        destination.unlink(missing_ok=True)
                    else:
                        backup.replace(destination)
                except OSError as rollback_error:
                    failures.append(rollback_error)
            if len(failures) > 1:
                cleanup.pop_all()
                raise BaseExceptionGroup(
                    "Restore the original files from the kept backups", failures
                )
            raise


def prepare(work: Path, study: Path) -> dict[Path, Path | None]:
    """Refresh the downstream files against an isolated copy of the checkout."""
    stage = work / "publication"
    stage.mkdir()
    tracked = subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT)
    for name in filter(None, tracked.split(b"\0")):
        path = Path(os.fsdecode(name))
        source = ROOT / path
        if source.is_file() or source.is_symlink():
            target = stage / path
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target, follow_symlinks=False)

    recording = stage / RECORDING.relative_to(ROOT)
    drafts = RECORDING.parent / "drafts"
    files: dict[Path, Path | None] = {RECORDING: recording}
    shutil.copy2(study / RECORDING.name, recording)
    for draft in sorted(drafts.glob("*.json")):
        target = stage / draft.relative_to(ROOT)
        shutil.copy2(study / "drafts" / draft.name, target)
        files[draft] = target

    subprocess.run(
        [
            sys.executable,
            "-m",
            "docs._tools.sessions",
            "--update",
            "--stage",
            "9",
            "--stage",
            "10",
        ],
        cwd=stage,
        check=True,
    )
    output = stage / OUTPUT.relative_to(ROOT)
    names = {MANIFEST, "live-run.txt", "export-live-export.txt"}
    for filename in ("live-run.txt", "export-live-export.txt"):
        text = normalize((work / "output" / filename).read_text(encoding="utf-8"), work)
        if not text.strip():
            raise ValueError(f"empty live transcript: {filename}")
        (output / filename).write_text(
            text.replace("model-live", "my-live"), encoding="utf-8"
        )
    coloured_outputs(output)
    for pattern in ("9-*.txt", "10-*.txt"):
        names.update(path.name for path in output.glob(pattern))
        names.update(path.name for path in OUTPUT.glob(pattern))
    for name in sorted(names):
        staged = output / name
        if (
            name in (MANIFEST, "live-run.txt", "export-live-export.txt")
            and not staged.is_file()
        ):
            raise FileNotFoundError(staged)
        files[OUTPUT / name] = staged if staged.is_file() else None
    return files


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("work", type=Path)
    parser.add_argument("study", type=Path)
    args = parser.parse_args()

    def interrupt(signum: int, _frame: object) -> None:
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, interrupt)
    checkout = os.open(ROOT, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(checkout, fcntl.LOCK_EX)
        publish(prepare(args.work, args.study))
    finally:
        os.close(checkout)


if __name__ == "__main__":
    main()
