"""A small viewer that reads `awere read views --follow` (spec S8 8.3).

    python -m examples.viewer RUN [-e DIR | --path P] [--format F] [--instance I]

It is a program the user runs and trusts: the framework has no HTTP server and no
browser assets, only the feed `awere.cli.views`. The viewer keeps the state of each
stream (one instance and one format) the way its format says. This one reads any
format whose views are JSON objects. A sync view replaces the view state.
A patch updates the members it names once a sync view has supplied the state.
A closing gap has no data to display. The viewer draws `warehouse.floor` as a
grid and prints the members of other formats as text.

The viewer prints the view state after each update, including from a finished run. A
followed read closes with `awere.cli.ended`.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Iterable, Iterator
from typing import Any, TextIO


class Stream:
    """The state of one stream: what a reader of the format has built from its views."""

    def __init__(self) -> None:
        self.state: dict[str, Any] | None = None
        self.skipped = 0

    def apply(self, view: dict[str, Any]) -> bool:
        """Apply one `awere.cli.views` line; False when it was not applied."""
        if view["sync"]:
            self.state = dict(view["data"])
            return True
        if view["gap"] > 0 and view["data"] is None:
            return False  # a stream that ends in a gap (S8 8.2): nothing to apply
        if self.state is None:
            self.skipped += 1  # a patch to a state that this viewer does not have
            return False
        self.state.update(view["data"])
        return True


def render(instance: str, format_name: str, t: float, state: dict[str, Any]) -> str:
    """Draw a warehouse floor or list the members of the view state."""
    header = f"[{t:7.2f} s] {instance}/{format_name}:"
    if format_name == "warehouse.floor":
        grid = [["."] * state["width"] for _ in range(state["height"])]
        for x, y in state["blocked"]:
            grid[y][x] = "#"
        packages = state["packages"]
        for package in packages.values():
            if package["status"] == "available":
                x, y = package["origin"]
                grid[y][x] = "*"
        for name, robot in state["robots"].items():
            x, y = robot["position"]
            grid[y][x] = name[-1].upper()
        score = f"tick {state['tick']}, {state['deliveries']}/{len(packages)} delivered"
        return "\n".join([f"{header} {score}", *("".join(row) for row in grid)])
    members = " ".join(f"{key}={state[key]}" for key in sorted(state))
    return f"{header} {members}"


def watch(lines: Iterable[str], timebase: int, out: TextIO) -> dict[str, Stream]:
    """Read CLI JSON lines, draw the view state and stop at the `ended` line."""
    streams: dict[tuple[str, str], Stream] = {}
    for text in lines:
        document = json.loads(text)
        if document["format"] == "awere.cli.ended":
            print(f"ended: {document['state']}", file=out, flush=True)
            break
        if document["format"] != "awere.cli.views":
            continue
        key = (document["instance"], document["format_name"])
        stream = streams.setdefault(key, Stream())
        if stream.apply(document):
            assert stream.state is not None
            t = document["position"]["t"] / timebase
            print(render(*key, t, stream.state), file=out, flush=True)
    return {
        f"{instance}/{name}": stream for (instance, name), stream in streams.items()
    }


def feed(arguments: list[str], follow: bool) -> Iterator[str]:
    """The lines of `awere read views ... --jsonl`, as the command prints them."""
    command = [sys.executable, "-m", "awere", "read", "views", *arguments, "--jsonl"]
    if follow:
        command.append("--follow")
    process = subprocess.Popen(command, stdout=subprocess.PIPE, text=True)
    assert process.stdout is not None
    try:
        yield from process.stdout
    finally:
        process.stdout.close()
        process.terminate()
        process.wait()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="viewer", description=__doc__)
    parser.add_argument("--timebase", type=int, default=1_000_000_000)
    parser.add_argument("--follow", action="store_true")
    options, rest = parser.parse_known_args(argv)
    streams = watch(feed(rest, options.follow), options.timebase, sys.stdout)
    for name, stream in sorted(streams.items()):
        if stream.skipped:
            print(f"{name}: {stream.skipped} patches skipped before a sync view")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
