"""Record the migration examples from freshly built AWERE wheels."""

from __future__ import annotations

import argparse
import os
import re
import shlex
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from docs._tools.sessions import install_workspace_wheels
from tests.support.processes import captured_command

ROOT = Path(__file__).resolve().parents[2]
TRANSCRIPTS = ROOT / "docs/_sessions/migrate"


def wheel_environment(root: Path) -> dict[str, str]:
    """Build the three workspace distributions and install them in a fresh venv."""
    environment = os.environ.copy()
    environment.pop("PYTHONPATH", None)
    bin_dir = install_workspace_wheels(root, environment)
    environment["PATH"] = os.pathsep.join((str(bin_dir), environment.get("PATH", "")))
    environment["XDG_CACHE_HOME"] = str(root / "cache")
    environment["AWERE_IMAGE_STORE"] = str(root / "images")
    environment["UV_PYTHON"] = sys.executable
    environment["VIRTUAL_ENV"] = str(bin_dir.parent)
    environment["NO_COLOR"] = "1"
    environment["COLUMNS"] = "80"
    environment["PYTHONIOENCODING"] = "utf-8"
    return environment


class Session:
    """Capture commands and their output in named sections for MkDocs snippets."""

    def __init__(self, root: Path, environment: dict[str, str]) -> None:
        self.root = root
        self.cwd = root
        self.environment = environment
        self.lines: list[str] = []
        root.mkdir()

    def section(self, name: str) -> None:
        if self.lines:
            self.lines.extend((f"--8<-- [end:{self.section_name}]", ""))
        self.section_name = name
        self.lines.append(f"--8<-- [start:{name}]")

    def cd(self, path: str) -> None:
        self.cwd = (self.cwd / path).resolve(strict=True)
        self.lines.append(f"$ cd {shlex.quote(path)}")

    def run(
        self,
        command: str,
        *,
        status: int = 0,
        excerpt: str | None = None,
        timeout: int = 150,
    ) -> None:
        result = captured_command(
            shlex.split(command),
            cwd=self.cwd,
            environment=self.environment,
            timeout=timeout,
            combine_output=True,
        )
        if result.returncode != status:
            raise RuntimeError(
                f"{command} exited {result.returncode}, wanted {status}\n{result.stdout}"
            )
        output = result.stdout.replace(str(self.root), "/work")
        output = re.sub(
            r"sha256([:-])(?:[0-9a-f]{64}|[0-9a-f]{12})\b", r"sha256\1<digest>", output
        )
        output = re.sub(r"\d{8}T\d{6}-[a-z0-9]{8}", "<run-id>", output)
        if excerpt:
            selected = [line for line in output.splitlines() if re.match(excerpt, line)]
            if not selected:
                raise RuntimeError(
                    f"{command} printed no lines matching {excerpt}\n{output}"
                )
            output = "\n".join(selected) + "\n…"
        self.lines.append(f"$ {command}")
        self.lines.extend(output.rstrip().splitlines())

    def transcript(self) -> str:
        return "\n".join((*self.lines, f"--8<-- [end:{self.section_name}]", ""))


def grades(session: Session) -> None:
    from tests.support.adoption import adoption_project

    adoption_project(session.root)
    for component in ("Recorded", "Continuable", "Deterministic", "Snapshotless"):
        session.section(component.lower())
        session.run(
            f"awere-sdk check adoption.counter:{component} --timeout 15",
            excerpt=r"grade:|for |to keep ",
            timeout=90,
        )


def templates(session: Session) -> None:
    session.section("kinds")
    session.run("awere-sdk init --list-templates")
    session.run("awere-sdk init game --template unknown", status=64)
    session.section("scaffold")
    session.run("awere init game-study")
    session.cd("game-study")
    session.run("awere-sdk init game --template turn-based")
    session.cd("game")
    session.section("pack")
    session.run("awere-sdk pack")
    session.cd("..")
    session.run("awere install game/build", excerpt=r"installed:")
    session.section("plan")
    session.run("awere run study-setup --plan")
    session.section("outside")
    session.cd("..")
    session.run("awere-sdk init source_game --template turn-based")
    assert not (session.cwd / "source_game/.awere").exists()
    assert not (session.cwd / "source_game/drafts").exists()
    session.run("awere-sdk init blank_game")
    assert not (session.cwd / "blank_game/.awere").exists()


SESSIONS = {
    "grades": grades,
    "templates": templates,
}


def replay(name: str, root: Path, environment: dict[str, str]) -> str:
    """Run a session from an empty directory and return its transcript."""
    session = Session(root / name, environment)
    SESSIONS[name](session)
    return session.transcript()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--update", action="store_true", required=True)
    parser.add_argument("--session", choices=SESSIONS)
    arguments = parser.parse_args()
    with TemporaryDirectory(prefix="migrate-") as directory:
        root = Path(directory)
        environment = wheel_environment(root)
        for name in (arguments.session,) if arguments.session else SESSIONS:
            (TRANSCRIPTS / f"{name}.txt").write_text(
                replay(name, root, environment), encoding="utf-8"
            )


if __name__ == "__main__":
    main()
