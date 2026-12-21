"""`awere completion SHELL` and the names that completion offers: runs, checkpoints,
saved inputs, data, components, instances, schemas, routes and credentials.

They come from the experiment that the command would use (`-e DIR` on the line, else
the nearest `.awere`), read as files and through read-only SQLite connections that
never wait: nothing is written, no lock of the experiment is taken, and a run in
progress is read as it stands. Whatever cannot be read offers nothing.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import stat
import sys
from collections import Counter
from contextlib import closing
from pathlib import Path
from typing import Any

from awere.base.experiment_layout import AWERE_DIRECTORY, STORE, STORE_MARKER
from awere.base.refusal import Refused
from awere.base.sqlite_sidecars import Sidecars
from awere.cli import completion
from awere.cli.completion import Answer, Position
from awere.cli.output import EXIT_SUCCESS, Output, UsageError, cut_text, seconds_text
from awere.cli.parser import build_parser, input_argument, run_id_argument
from awere.experiment.discovery import marker
from awere.experiment.ids import RUN_ID_PATTERN, is_run_id
from awere.experiment.layout import entry_mode

EXPORT_SUFFIX = ".awere-run"
"""As `awere.experiment.directory.EXPORT_SUFFIX`."""
CHECKPOINT_SUFFIX = ".awere-ckpt"
"""As `awere.experiment.directory.CHECKPOINT_SUFFIX`."""
EXPERIMENT_SUFFIX = ".awere-exp"
DESCRIBED = 100
"""The most runs whose status a Tab reads."""
type Words = list[tuple[str, str]]


def _completion(options: argparse.Namespace, out: Output) -> int:
    """Print the completion script of a shell."""
    del out
    sys.stdout.write(completion.script("awere", options.shell))
    return EXIT_SUCCESS


def complete(arguments: list[str]) -> int:
    """Answer the script at Tab (`awere __complete ...`)."""
    return completion.main(build_parser(), arguments, values)


def values(position: Position) -> Answer | None:
    """The names for the value at the cursor, or None when the parser decides (files
    for a path, else nothing)."""
    try:
        return _values(position, _root(position))
    except (
        AttributeError,
        OSError,
        ValueError,
        LookupError,
        TypeError,
        sqlite3.Error,
        Refused,
        UsageError,
    ):
        return None


def _values(position: Position, root: Path | None) -> Answer | None:
    action, given = position.action, position.given
    assert action is not None
    dest, handler = action.dest, position.parser.get_default("handler")
    if dest == "resource":
        from awere.base.lock.reading import RESOURCE_MINIMUMS

        used = {value.partition("=")[0] for value in given.get(dest, ())}
        return Answer([(f"{key}=", "") for key in RESOURCE_MINIMUMS if key not in used])
    if dest in ("spec", "changes"):
        kind = "specs" if dest == "spec" else "changes"
        try:
            return Answer([] if root is None else _saved(root, kind), files=True)
        except OSError:
            return Answer(files=True)
    if dest == "component" and "path" in given:
        release = _json(Path(given["path"][-1]) / "awere-release.json")
        return Answer([(name, "") for name in release["components"]])
    if dest in ("schema_id", "schema_version", "more"):
        return _schemas(root, position)
    if dest == "schema_selector":
        return Answer(_schema_names(root) if root is not None else [])
    if dest == "experiment_export":
        return Answer(files=True, file_suffixes=(EXPERIMENT_SUFFIX,))
    if dest == "path" and (
        "--path" in action.option_strings or handler == "exchange_commands:_import"
    ):
        suffixes = (EXPORT_SUFFIX, CHECKPOINT_SUFFIX)
        if handler == "read:_progress":
            suffixes = (EXPORT_SUFFIX,)
        return Answer(files=True, file_suffixes=suffixes)
    if dest == "value":
        return Answer(files=True)
    if dest == "credential" and "spec" in given:
        spec = input_argument(given["spec"][-1])
        path = (
            spec if isinstance(spec, Path) else _needed(root) / "specs" / f"{spec}.json"
        )
        document = _json(path)
        live_credentials = {
            name
            for route in document.get("network", {}).get("routes", {}).values()
            if route.get("target") == "real"
            for name in route.get("credentials", [])
        }
        return Answer(
            [
                (f"{name}=", "")
                for name, identity in document.get("credential_identities", {}).items()
                if identity.get("use") != "mediated" or name in live_credentials
            ]
        )
    reading_checkpoints = dest == "names" and handler == "read:_checkpoints"
    if dest == "names" and "path" in given:
        if reading_checkpoints and position.index == 0:
            return Answer(_checkpoints(Path(given["path"][-1]), given))
        return Answer()
    if dest == "selectors":
        kind = position.parser.get_default("kind")
        if kind == "image":
            from awere.image.store import Store

            return Answer(
                [(image.digest, image.reference or "") for image in Store().images()]
            )
        return (
            Answer(_remove_names(root, kind, position))
            if root is not None
            else Answer()
        )
    if root is None:
        return None
    if action.type is run_id_argument or (dest == "names" and position.index == 0):
        local = handler in ("run_commands:_restore", "exchange_commands:_export_run")
        return Answer(_runs(root, position, local_only=local))
    if dest == "checkpoint" or (reading_checkpoints and position.index == 1):
        return Answer(
            _checkpoints(
                _run_of(
                    root,
                    given,
                    sources=handler
                    in (
                        "run_commands:_derive",
                        "read:_checkpoints",
                        "exchange_commands:_export_checkpoint",
                    ),
                ),
                given,
            )
        )
    if dest == "name" and handler == "spec_commands:_show":
        kind = position.parser.get_default("input_kind")
        return Answer(_saved(root, "specs" if kind == "run_spec" else "changes"))
    if dest in ("instance", "source") or (dest == "credential" and "run" in given):
        lock = _lock(_run_of(root, given))
        if dest == "instance":
            return Answer([(name, "") for name in lock["instances"]])
        if dest == "source":
            route, equals, _ = position.word.partition("=")
            real = [
                name
                for name, spec in lock["network"].get("routes", {}).items()
                if spec["target"] == "real"
            ]
            if equals and route in real:
                return Answer(
                    [(f"{route}={mode}", "") for mode in ("live", "recorded", "cached")]
                )
            return Answer([(f"{name}=", "") for name in real])
        return Answer([(f"{name}=", "") for name in lock["credential_identities"]])
    return None


def _remove_names(root: Path, kind: str, position: Position) -> Words:
    if kind in ("run", "source", "views"):
        return _runs(
            root, position, sources=kind == "source", imported_only=kind == "source"
        )
    if kind in ("spec", "change"):
        return _saved(root, kind + "s")
    if kind == "schema":
        return _schema_names(root)
    index_path = root / "index.json"
    index = _json(index_path) if index_path.exists() else {"components": [], "data": []}
    pool = "components" if kind == "component" else "data"
    present = {
        file.name.replace("sha256-", "sha256:", 1)
        for file in (root / pool).glob("sha256-*")
        if file.is_dir() and not file.is_symlink()
    }
    rows = index[pool]
    if kind == "component":
        counts = Counter(row["name"] for row in rows)
        names = {name for name, count in counts.items() if count == 1}
        names.update(f"{row['name']}@{row['version']}" for row in rows)
        present.difference_update(row["digest"] for row in rows)
    else:
        names = {name for row in rows for name in row["names"]}
        present.update(row["digest"] for row in rows)
    return [(word, "") for word in sorted(names | present)]


def _needed(root: Path | None) -> Path:
    if root is None:
        raise LookupError("no experiment")
    return root


def _root(position: Position) -> Path | None:
    """The `.awere` directory of the experiment that the command would use."""
    if chosen := position.given.get("experiment"):
        root = Path(chosen[-1]).expanduser() / AWERE_DIRECTORY
        mode = entry_mode(root)
        return root if mode is not None and stat.S_ISDIR(mode) else None
    here = Path.cwd()
    for directory in (here, *here.parents):
        mode, descriptor = marker(directory)
        if mode is not None:
            return directory / AWERE_DIRECTORY if stat.S_ISDIR(mode) else None
        if descriptor is not None:
            return None
    return None


def _json(path: Path) -> Any:
    with path.open("rb") as stream:
        return json.loads(stream.read())


def _entries(root: Path, *, sources: bool = True) -> list[tuple[str, Path | None]]:
    """The run ids of `runs/` with their directories, then those of `sources/`."""
    found: list[tuple[str, Path | None]] = []
    if (root / "runs").is_dir():
        with os.scandir(root / "runs") as entries:
            found += [
                (e.name, Path(e.path))
                for e in entries
                if is_run_id(e.name) and e.is_dir(follow_symlinks=False)
            ]
    if sources and (root / "sources").is_dir():
        for name in os.listdir(root / "sources"):
            if name.endswith(EXPORT_SUFFIX):
                found.append((name.removesuffix(EXPORT_SUFFIX), None))
            elif name.endswith(CHECKPOINT_SUFFIX):
                found.append((name.rpartition(".sha256-")[0], None))
    return sorted(
        ((run, place) for run, place in found if is_run_id(run)),
        key=lambda entry: entry[0],
    )


def _name(run: str) -> str | None:
    match = RUN_ID_PATTERN.fullmatch(run)
    return None if match is None else match["name"]


def _runs(
    root: Path,
    position: Position,
    *,
    sources: bool = True,
    imported_only: bool = False,
    local_only: bool = False,
) -> Words:
    """Each run by its name, or by its full id when the name is not unique; the full
    ids of a word that starts like one. Described (zsh) by status and start time; the
    status only of the runs that match the word, when at most `DESCRIBED` do, since
    each costs a read."""
    by_id: dict[str, Path | None] = {}
    for run, place in _entries(root, sources=sources):
        if not imported_only or place is None:
            by_id.setdefault(run, place)
    entries = list(by_id.items())
    counts = Counter(_name(run) for run, _ in entries)
    found: list[tuple[str, str, Path | None]] = []
    for run, place in entries:
        if local_only and place is None:
            continue
        name = _name(run)
        unique = name is not None and counts[name] == 1
        if unique:
            found.append((name, run, place))
        if not unique or (position.word and run.startswith(position.word)):
            found.append((run, run, place))
    if not position.describe:
        return [(word, "") for word, _, _ in found]
    shown = [word.startswith(position.word) for word, _, _ in found]
    few = sum(shown) <= DESCRIBED
    return [
        (word, _about(run, place, status=few and show))
        for (word, run, place), show in zip(found, shown, strict=True)
    ]


def _about(run: str, place: Path | None, *, status: bool) -> str:
    """A run's status and start time."""
    time = run[:15]
    started = f"started {time[:4]}-{time[4:6]}-{time[6:8]} {time[9:11]}:{time[11:13]}"
    if place is None:
        return f"imported, {started}"
    if not status:
        return started
    try:
        with closing(_store(place)) as store:
            row = store.execute(
                "SELECT json_extract(CAST(payload_json AS TEXT), '$.state')"
                " FROM metadata_records WHERE kind = 'attempt' ORDER BY"
                " json_extract(CAST(payload_json AS TEXT), '$.number') DESC LIMIT 1"
            ).fetchone()
    except (OSError, sqlite3.Error):
        return started
    return f"{'created' if row is None else row[0]}, {started}"


def _run_of(root: Path, given: dict[str, list[str]], *, sources: bool = False) -> Path:
    """The run directory that the RUN on the line selects, as S11 11.2 item 2 selects
    it: a full id, then a name of one run, then a unique id prefix."""
    word = (given.get("run") or given.get("names") or [""])[0]
    entries = dict(reversed(_entries(root, sources=sources)))
    named = [run for run in entries if _name(run) == word]
    prefixed = [run for run in entries if run.startswith(word)]
    (chosen,) = [word] if word in entries else named if len(named) == 1 else prefixed
    place = entries[chosen]
    return place if place is not None else root / "sources" / f"{chosen}{EXPORT_SUFFIX}"


def _store(run: Path) -> sqlite3.Connection:
    """The run's database, opened as `awere.storage.backend.sqlite.read_only_target`
    opens it: immutable when stopped, read-only when live, never when a crash left
    it to be repaired. The connection never waits for a lock.

    Raises:
        OSError: the store cannot be read without repairing it.
    """
    path = run / STORE / STORE_MARKER
    query, problem = Sidecars(path).read_mode()
    if problem is not None:
        raise OSError(problem)
    return sqlite3.connect(f"{path.absolute().as_uri()}?{query}", uri=True, timeout=0)


def _object(store: sqlite3.Connection, digest: str) -> Any:
    """A JSON object stored as a row (objects above 1 MiB are files: none)."""
    row = store.execute(
        "SELECT data FROM objects WHERE digest = ?", (bytes.fromhex(digest[7:]),)
    ).fetchone()
    return json.loads(row[0])


def _lock(run: Path) -> Any:
    with closing(_store(run)) as store:
        return _run_lock(store)


def _run_lock(store: sqlite3.Connection) -> Any:
    (record,) = store.execute(
        "SELECT CAST(payload_json AS TEXT) FROM metadata_records WHERE kind = 'run'"
    ).fetchone()
    return _object(store, json.loads(record)["lock"]["digest"])


def _checkpoints(run: Path, given: dict[str, list[str]]) -> Words:
    """The checkpoints of a run, newest first, with their logical time."""
    if run.is_file() and run.suffix in (EXPORT_SUFFIX, CHECKPOINT_SUFFIX):
        from awere.cli.args import key_value
        from awere.runs import open_run

        with open_run(run, key=key_value(given.get("key", [None])[-1])) as history:
            timebase = history.lock().timebase
            return [
                (checkpoint.name, cut_text(checkpoint.cut, timebase))
                for checkpoint in reversed(history.checkpoints())
            ]
    with closing(_store(run)) as store:
        timebase = _run_lock(store).get("timebase")
        found: list[tuple[int, int, str, Any]] = []
        for (text,) in store.execute(
            "SELECT CAST(payload_json AS TEXT) FROM metadata_records"
            " WHERE kind = 'attempt'"
        ):
            attempt = json.loads(text)
            start = attempt["start"]
            if start["kind"] == "derived":
                cut = _object(store, start["checkpoint"]["digest"])["cut"]
                found.append((attempt["number"], 0, start["name"], cut))
        for stream, sequence, text in store.execute(
            "SELECT stream_id, sequence, CAST(payload_json AS TEXT)"
            " FROM journal_records WHERE record_type = 'run.checkpoint_published'"
        ):
            published = json.loads(text)
            number = int(stream.rpartition(":attempt-")[2])
            found.append((number, sequence, published["name"], published["cut"]))
    words: Words = []
    for _, _, name, cut in sorted(found, key=lambda item: item[:2], reverse=True):
        time = cut.get("time")
        when = isinstance(time, int) and f"at {seconds_text(time, timebase)}"
        words.append((name, when or cut_text(cut, timebase)))
    return words


def _saved(root: Path, kind: str) -> Words:
    """The saved run specs (`specs`) or change sets (`changes`)."""
    return [
        (name.removesuffix(".json"), "")
        for name in sorted(os.listdir(root / kind))
        if name.endswith(".json")
    ]


def _schema_names(root: Path) -> Words:
    words: Words = []
    for directory in sorted((root / "schemas").glob("*")):
        if directory.is_symlink() or not directory.is_dir():
            continue
        versions = sorted(
            path.stem
            for path in directory.glob("*.json")
            if path.is_file() and not path.is_symlink()
        )
        words.extend((f"{directory.name}@{version}", "") for version in versions)
        if len(versions) == 1:
            words.append((directory.name, ""))
    return words


def _schemas(root: Path | None, position: Position) -> Answer:
    """Schema ids and versions of `schema validate ... ID VERSION VALUE [ID VERSION
    VALUE ...]`: from the release on the line, else the experiment's schema pool."""
    given, dest = position.given, position.action.dest if position.action else ""
    step = position.index % 3 if dest == "more" else 0 if dest == "schema_id" else 1
    if step == 2:
        return Answer(files=True)
    try:
        release = _json(Path(given["release"][0]) / "awere-release.json")
        pairs = [(entry["id"], entry["version"]) for entry in release["schemas"]]
    except (LookupError, OSError, ValueError):
        if root is None:
            return Answer()
        pool = root / "schemas"
        pairs = [
            (schema, version.removesuffix(".json"))
            for schema in sorted(os.listdir(pool))
            for version in sorted(os.listdir(pool / schema))
        ]
    if step == 0:
        return Answer([(schema, "") for schema in dict(pairs)])
    schema = [*given.get("schema_id", []), *given.get("more", [])][-1]
    return Answer([(version, "") for name, version in pairs if name == schema])
