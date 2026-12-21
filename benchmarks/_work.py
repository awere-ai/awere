"""Output directories and subprocess settings shared by the benchmarks."""

import argparse
import os
from pathlib import Path

REPOSITORY = Path(__file__).resolve().parents[1]
OUTPUT_HELP = "create an output directory at a path that does not exist"


def new_output(parser: argparse.ArgumentParser, path: Path) -> Path:
    path = path.absolute()
    try:
        path.mkdir(parents=True)
    except OSError as error:
        parser.error(f"cannot create output directory: {error}")
    return path


def variant_environment(variant: str, baseline: Path | None) -> dict[str, str]:
    environment = os.environ.copy()
    paths = [str(REPOSITORY)]
    if variant == "a":
        if baseline is None:
            raise ValueError("variant a needs --baseline-src")
        paths.insert(0, str(baseline.resolve()))
    environment["PYTHONPATH"] = os.pathsep.join(paths)
    return environment
