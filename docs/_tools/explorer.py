"""Record the example explorer from fresh wheels and write its site assets."""

from __future__ import annotations

import json
import shlex
from datetime import UTC, datetime
from itertools import zip_longest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

if __package__:
    from .sessions import ROOT, command, wheel_environment
else:
    from sessions import ROOT, command, wheel_environment

ASSETS = ROOT / "docs/assets/explorer"
SIZE_LIMIT = 200_000
CHECKPOINT = "cp-1-1"
EXAMPLES = {
    "warehouse": ("warehouse-setup", "robot-waits", "world"),
    "meeting": ("meeting-setup", "ben-forgets", "room"),
    "chess": ("chess-setup", "first-move", "world"),
}
SESSION_ORDER = (
    "pack",
    "install",
    "run",
    "checkpoint",
    "digest_a",
    "restore",
    "digest_a",
    "derive",
    "digest_b",
)


def lines(output: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in output.splitlines()]


def commands_for(example: str) -> dict[str, list[str]]:
    spec, change, _ = EXAMPLES[example]
    return {
        "setup": ["awere-sdk", "example", example, f"my-{example}"],
        "pack": ["awere-sdk", "pack", example],
        "install": ["awere", "install", f"{example}/build/"],
        "run": ["awere", "run", spec],
        "checkpoint": ["awere", "read", "checkpoints", spec, "--json"],
        "restore": ["awere", "restore", spec, CHECKPOINT],
        "derive": ["awere", "derive", spec, CHECKPOINT, "-c", change],
        "digest_a": ["awere", "read", "trajectory", spec, "--digest", "--json"],
        "digest_b": ["awere", "read", "trajectory", change, "--digest", "--json"],
    }


class Explorer:
    """Run the same public commands the player displays."""

    def __init__(self, root: Path) -> None:
        self.root = root
        # The SDK imports the chess project while packing its component declarations.
        self.env = wheel_environment(root, "python-chess==1.999")

    def record(self, example: str) -> dict[str, Any]:
        spec, change, instance = EXAMPLES[example]
        experiment = self.root / f"my-{example}"

        def run(*args: str, cwd: Path = experiment) -> str:
            result = command(list(args), cwd, self.env)
            if result.returncode:
                raise RuntimeError(f"{example}: {shlex.join(args)}\n{result.stdout}")
            return result.stdout

        commands = commands_for(example)
        run(*commands["setup"], cwd=self.root)
        run(*commands["pack"])
        run(*commands["install"])
        change_set = json.loads(run("awere", "show", "change", change))
        if (
            json.loads((experiment / "drafts" / f"{change}.json").read_text())
            != change_set
        ):
            raise ValueError(f"{example}: the saved change differs from the draft")
        run(*commands["run"], "--plan")
        run(*commands["run"])
        original = lines(run("awere", "read", "trajectory", spec, "--jsonl"))
        digests = {"run": json.loads(run(*commands["digest_a"]))["digest"]}
        evidence_a = lines(
            run("awere", "read", "evidence", spec, "--jsonl", "--instance", instance)
        )
        (cut,) = [row["record"] for row in original if row["part"] == "cuts"]
        (checkpoint,) = json.loads(run(*commands["checkpoint"]))["checkpoints"]
        if checkpoint["name"] != CHECKPOINT:
            raise ValueError(f"{example}: expected checkpoint {CHECKPOINT}")

        run(*commands["restore"], "--plan")
        run(*commands["restore"])
        restored = lines(run("awere", "read", "trajectory", spec, "--jsonl"))
        digests["restore"] = json.loads(run(*commands["digest_a"]))["digest"]
        evidence_restored = lines(
            run("awere", "read", "evidence", spec, "--jsonl", "--instance", instance)
        )
        attempts = json.loads(run("awere", "read", "summary", spec, "--json"))[
            "attempts"
        ]
        first, second = attempts
        if (first["number"], second["number"]) != (1, 2):
            raise ValueError(f"{example}: expected two attempts of run a")
        if original != restored or digests["run"] != digests["restore"]:
            raise ValueError(f"{example}: restore changed the trajectory of run a")

        run(*commands["derive"], "--plan")
        run(*commands["derive"])
        derived = lines(
            run("awere", "read", "trajectory", change, "--lineage", "--jsonl")
        )
        digests["derive"] = json.loads(run(*commands["digest_b"]))["digest"]
        evidence_b = lines(
            run(
                "awere",
                "read",
                "evidence",
                change,
                "--jsonl",
                "--instance",
                instance,
            )
        )
        changed = first_change(original, derived)
        changed_message = changed["derive"] or changed["run"]
        if changed_message["position"][0] < cut["time"]:
            raise ValueError(
                f"{example}: the first changed message is before the checkpoint"
            )

        # Keep the evidence payload and its logical position. Attempt IDs, wall time and
        # temporary paths are runtime metadata and do not enter the published recording.
        frames = {
            "run": frames_for(evidence_a),
            "restore": frames_for(
                [row for row in evidence_restored if row["attempt"] == second["id"]]
            ),
            "derive": frames_for(evidence_b),
        }
        if not all(frames.values()):
            raise ValueError(f"{example}: a replay track has no evidence")
        shown = {key: shlex.join(args) for key, args in commands.items()}
        recording = {
            "example": example,
            "awere_version": first["framework_version"],
            "recorded_on": datetime.now(UTC).date().isoformat(),
            "commands": shown,
            "session": [
                *(["pip install python-chess"] if example == "chess" else []),
                shown["setup"],
                f"cd my-{example}",
                *(shown[key] for key in SESSION_ORDER),
            ],
            "checkpoint": {"name": CHECKPOINT, "cut": cut},
            "change_set": change_set,
            "digests": digests,
            "frames": frames,
            "first_changed_message": changed,
        }
        if example == "meeting":
            setup = json.loads(run("awere", "show", "spec", spec))
            recording["calendars"] = {
                name: row["config"]
                for name, row in setup["instances"].items()
                if name != instance
            }
        return recording


def frames_for(evidence: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{"t": row["t"], "state": row["record"]} for row in evidence]


def first_change(
    original: list[dict[str, Any]], derived: list[dict[str, Any]]
) -> dict[str, Any]:
    """Compare causal outputs in order, with the CLI's joined prefix for run b."""
    keys = ("position", "sender", "port", "value")
    messages = [
        [
            {key: row["record"][key] for key in keys}
            for row in track
            if row["part"] == "outputs"
        ]
        for track in (original, derived)
    ]
    for before, after in zip_longest(*messages):
        if before != after:
            return {"run": before, "derive": after}
    raise ValueError("the change set did not change a message")


def encoded(recording: dict[str, Any]) -> bytes:
    """Write canonical local assets and check their published size budget."""
    body = (
        json.dumps(recording, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode()
    if len(body) > SIZE_LIMIT:
        raise ValueError(
            f"{recording['example']}: recording is over {SIZE_LIMIT} bytes"
        )
    return body


def main() -> None:
    with TemporaryDirectory(prefix="explorer-") as directory:
        explorer = Explorer(Path(directory))
        recordings = [explorer.record(example) for example in EXAMPLES]
    bodies = {
        f"{recording['example']}.json": encoded(recording) for recording in recordings
    }
    ASSETS.mkdir(parents=True, exist_ok=True)
    for filename, body in bodies.items():
        (ASSETS / filename).write_bytes(body)


if __name__ == "__main__":
    main()
