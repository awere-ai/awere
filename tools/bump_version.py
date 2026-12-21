"""Set the AWERE release version in the distributions, examples and uv.lock."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DISTRIBUTIONS = (
    ("awere", "pyproject.toml", "src/awere/version.py"),
    (
        "awere-sdk",
        "packages/awere-sdk/pyproject.toml",
        "packages/awere-sdk/src/awere_sdk/_version.py",
    ),
    (
        "awere-verify",
        "packages/awere-verify/pyproject.toml",
        "packages/awere-verify/src/awere_verify/__init__.py",
    ),
)
VERSION_LITERAL = re.compile(rb'^(__version__(?:: Final)? = ")[^"\r\n]+(")', re.M)
SDK_EXAMPLES = "packages/awere-sdk/src/awere_sdk/_authoring/examples"
SDK_PIN = re.compile(rb'("awere-sdk==)[^"\r\n]+(")')
TOOL_PIN = re.compile(rb'("awere(?:-verify)?==)[^"\r\n]+(")')


def check_recordings(root: Path = ROOT) -> None:
    """Check the version recorded by the Tutorial and the landing page."""
    version = tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"]
    tutorial = Path("docs/_snippets/out/0-version.txt")
    actual = (root / tutorial).read_text().strip()
    stale = [f"{tutorial} contains {actual!r}"] if actual != f"awere {version}" else []
    summary = Path("docs/_snippets/out/1-summary.txt")
    if f"AWERE version: {version}\n" not in (root / summary).read_text():
        stale.append(f"{summary} does not show AWERE version: {version}")
    for example in ("warehouse", "meeting", "chess"):
        recording = Path("docs/assets/explorer") / f"{example}.json"
        actual = json.loads((root / recording).read_text()).get("awere_version")
        if actual != version:
            stale.append(f"{recording} records {actual!r}")
    if stale:
        raise ValueError(
            f"Expected AWERE {version}. Refresh the release recordings:\n"
            + "\n".join(stale)
        )


def bump(version: str) -> None:
    """Update the workspace versions and shipped dependency pins together."""
    normalized = subprocess.run(
        ("uv", "version", "--dry-run", "--short", "--frozen", "--", version),
        cwd=ROOT,
        check=True,
        stdout=subprocess.PIPE,
    ).stdout.strip()
    originals = {ROOT / "uv.lock": (ROOT / "uv.lock").read_bytes()}
    updated = {}
    for _, project, source in DISTRIBUTIONS:
        path = ROOT / source
        originals[ROOT / project] = (ROOT / project).read_bytes()
        originals[path] = path.read_bytes()
        replacement, count = VERSION_LITERAL.subn(
            lambda match: match[1] + normalized + match[2], originals[path]
        )
        if count != 1:
            raise ValueError(f"{source} must define exactly one __version__ literal")
        updated[path] = replacement

    examples = sorted((ROOT / SDK_EXAMPLES).glob("*/pyproject.toml"))
    for path in examples:
        originals[path] = path.read_bytes()
        replacement, count = SDK_PIN.subn(
            lambda match: match[1] + normalized + match[2], originals[path]
        )
        if count != 1:
            raise ValueError(
                f"{path.relative_to(ROOT)} must define exactly one awere-sdk pin"
            )
        updated[path] = TOOL_PIN.sub(
            lambda match: match[1] + normalized + match[2], replacement
        )

    try:
        for package, _, _ in DISTRIBUTIONS:
            subprocess.run(
                (
                    "uv",
                    "version",
                    "--package",
                    package,
                    "--frozen",
                    "--",
                    version,
                ),
                cwd=ROOT,
                check=True,
            )
        for path, contents in updated.items():
            path.write_bytes(contents)
        subprocess.run(("uv", "lock"), cwd=ROOT, check=True)
    except (OSError, subprocess.CalledProcessError, KeyboardInterrupt):
        for path, contents in originals.items():
            if not path.exists() or path.read_bytes() != contents:
                path.write_bytes(contents)
        raise


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "version", nargs="?", help="the release version, such as 0.9.0 or 0.9.0rc1"
    )
    parser.add_argument(
        "--check-recordings",
        action="store_true",
        help="check the published recordings against the package version",
    )
    args = parser.parse_args()
    if args.check_recordings == (args.version is not None):
        parser.error("give a version to bump or use --check-recordings")
    try:
        if args.check_recordings:
            check_recordings()
        else:
            bump(args.version)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"bump_version: {error}\n")


if __name__ == "__main__":
    main()
