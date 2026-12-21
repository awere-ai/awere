"""Publication and crash recovery for the pools of one experiment."""

from __future__ import annotations

import errno
import fcntl
import os
import re
import secrets
import stat
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal, NoReturn, cast

from awere.base.canonical import canonical_bytes, parse_json_bytes
from awere.base.digest import sha256_text
from awere.base.filesystem import remove_tree
from awere.base.refusal import RefusalClass, Refused
from awere.base.refusing import refuse
from awere.base.versions import check_version
from awere.directories.verification import VERIFICATION_TEMP_PREFIX, verification_record
from awere.experiment.index import EMPTY_INDEX as EMPTY_INDEX
from awere.experiment.layout import (
    INDEX_FILE,
    JOURNAL_FILE,
    REMOVAL_PREFIX,
    entry_mode,
    rename_new,
)

JOURNAL_FORMAT = "awere.install-journal"
JOURNAL_VERSION = 1
JOURNAL = JOURNAL_FILE
INDEX = INDEX_FILE
NEXT_INDEX = "index.next.json"
CLEANUP_PENDING = "install_cleanup_pending"

Pool = Literal["components", "schemas", "data"]
State = Literal["prepared", "committed"]
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_POOL_PATH = re.compile(r"sha256-[0-9a-f]{64}")
_SCHEMA_PATH = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9_.:\-]*\.[A-Za-z0-9_.:\-]+/"
    r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.json"
)
_STAGE_PREFIX = "stage-"


def is_digest(value: object) -> bool:
    return isinstance(value, str) and _DIGEST.fullmatch(value) is not None


@dataclass(frozen=True, order=True)
class Entry:
    pool: Pool
    path: str

    def __post_init__(self) -> None:
        if self.pool not in ("components", "schemas", "data"):
            raise ValueError(f"unknown journal pool {self.pool!r}")
        pattern = _SCHEMA_PATH if self.pool == "schemas" else _POOL_PATH
        if not pattern.fullmatch(self.path):
            raise ValueError(f"invalid path {self.path!r} in pool {self.pool}")

    def target(self, root: Path) -> Path:
        """Locate a pool object without following a directory link."""
        path = root / self.pool / self.path
        for parent in reversed(path.relative_to(root).parents):
            if parent == Path("."):
                continue
            mode = entry_mode(root / parent)
            if mode is not None and not stat.S_ISDIR(mode):
                raise ValueError(f"{root / parent} is not a real directory")
        return path

    def present(self, root: Path) -> bool:
        target = self.target(root)
        mode = entry_mode(target)
        if mode is None:
            return False
        expected = stat.S_ISREG if self.pool == "schemas" else stat.S_ISDIR
        if not expected(mode):
            raise ValueError(f"{target} is not a regular {self.pool} entry")
        return True


@dataclass(frozen=True)
class Journal:
    state: State
    old_index: str | None
    new_index: str
    entries: tuple[Entry, ...]

    @classmethod
    def read(cls, data: bytes) -> Journal:
        doc = parse_json_bytes(data)
        check_version(doc, JOURNAL_FORMAT, highest=JOURNAL_VERSION)
        if not isinstance(doc, dict) or set(doc) != {
            "format",
            "version",
            "state",
            "old_index",
            "new_index",
            "entries",
        }:
            raise ValueError("invalid journal members")
        if doc["state"] not in ("prepared", "committed"):
            raise ValueError("invalid journal state")
        old, new = doc["old_index"], doc["new_index"]
        if (old is not None and not is_digest(old)) or not is_digest(new):
            raise ValueError("invalid index digest")
        raw_entries = doc["entries"]
        if not isinstance(raw_entries, list):
            raise ValueError("journal entries must be a list")
        entries = []
        for item in raw_entries:
            if (
                not isinstance(item, dict)
                or set(item) != {"pool", "path"}
                or not isinstance(item["pool"], str)
                or not isinstance(item["path"], str)
            ):
                raise ValueError("invalid journal entry")
            entries.append(Entry(cast(Pool, item["pool"]), item["path"]))
        if len(set(entries)) != len(entries):
            raise ValueError("duplicate journal entry")
        return cls(
            cast(State, doc["state"]),
            cast(str | None, old),
            cast(str, new),
            tuple(entries),
        )

    def to_bytes(self) -> bytes:
        return canonical_bytes(
            {
                "format": JOURNAL_FORMAT,
                "version": JOURNAL_VERSION,
                "state": self.state,
                "old_index": self.old_index,
                "new_index": self.new_index,
                "entries": [
                    {"pool": entry.pool, "path": entry.path} for entry in self.entries
                ],
            }
        )


@dataclass(frozen=True)
class View:
    """Index bytes and pool entries excluded by one held journal view."""

    index: bytes | None
    hidden: frozenset[Entry] = frozenset()
    index_error: OSError | ValueError | None = None

    def excludes(self, pool: Pool, path: str) -> bool:
        return any(entry.pool == pool and entry.path == path for entry in self.hidden)

    def paths(self, pool: Pool) -> frozenset[str]:
        return frozenset(entry.path for entry in self.hidden if entry.pool == pool)

    def index_bytes(self, root: Path) -> bytes | None:
        if self.index_error is not None:
            refuse(
                "experiment_index_invalid",
                f"reading the index in {root}",
                str(self.index_error),
                "restore index.json from version control or backup",
                RefusalClass.VALIDITY,
            )
        return self.index


def _read(path: Path) -> bytes | None:
    mode = entry_mode(path)
    if mode is None:
        return None
    if not stat.S_ISREG(mode):
        raise ValueError(f"{path.name} is not a regular file")
    return path.read_bytes()


def _digest(data: bytes | None) -> str | None:
    return None if data is None else sha256_text(data)


def _invalid(
    root: Path, why: Exception, restore: str, *, can_reconcile: bool = False
) -> NoReturn:
    fix = f"restore {restore} from version control or backup"
    if can_reconcile:
        fix = "run `awere gc --reconcile-journal` to recover the readable journal"
    refuse(
        "experiment_journal_invalid",
        f"using the experiment at {root}",
        str(why),
        fix,
        RefusalClass.VALIDITY,
    )


def _journal(root: Path) -> Journal | None:
    try:
        raw = _read(root / JOURNAL)
        return None if raw is None else Journal.read(raw)
    except (OSError, ValueError, RecursionError) as error:
        if getattr(error, "version_unsupported", False):
            refuse(
                "version_unsupported",
                f"using the experiment at {root}",
                str(error),
                getattr(error, "fix"),
                RefusalClass.VALIDITY,
            )
        _invalid(root, error, JOURNAL)


def _committed_index(
    root: Path, journal: Journal, *, reconcile: bool
) -> tuple[bytes, bool]:
    try:
        next_index = _read(root / NEXT_INDEX)
    except (OSError, ValueError):
        if not reconcile:
            raise
        next_index = None
    if next_index is not None and _digest(next_index) == journal.new_index:
        current = _digest(_read(root / INDEX))
        if current not in (None, journal.old_index, journal.new_index):
            raise ValueError("index.json matches neither old_index nor new_index")
        return next_index, True
    if next_index is not None and not reconcile:
        raise ValueError("index.next.json does not match new_index")
    index = _read(root / INDEX)
    if index is None or _digest(index) != journal.new_index:
        raise ValueError("index.json does not match new_index")
    return index, False


def _view(root: Path, journal: Journal | None) -> tuple[View, bool]:
    if journal is None:
        try:
            return View(_read(root / INDEX)), False
        except (ValueError, OSError) as error:
            return View(None, index_error=error), False
    try:
        if journal.state == "prepared":
            for entry in journal.entries:
                entry.present(root)
            index = _read(root / INDEX)
            if _digest(index) != journal.old_index:
                raise ValueError("index.json does not match old_index")
            return View(index, frozenset(journal.entries)), False
        index, promote = _committed_index(root, journal, reconcile=False)
        _check_placed(root, journal)
        return View(index), promote
    except (OSError, ValueError) as error:
        can_reconcile = False
        if journal.state == "committed":
            with suppress(OSError, ValueError):
                _committed_index(root, journal, reconcile=True)
                can_reconcile = True
        _invalid(root, error, INDEX, can_reconcile=can_reconcile)


def _check_placed(root: Path, journal: Journal) -> None:
    for entry in journal.entries:
        if not entry.present(root):
            raise ValueError(
                f"a committed pool entry is missing: {entry.pool}/{entry.path}"
            )


_VIEWS: ContextVar[dict[Path, View]] = ContextVar("experiment_views", default={})
os.register_at_fork(after_in_child=lambda: _VIEWS.set({}))


def current(root: Path) -> View | None:
    return _VIEWS.get().get(root.resolve())


@contextmanager
def hold_view(root: Path, *, writer: bool = False) -> Iterator[View]:
    """Read once and, on writer entry, recover before starting any new work."""
    root = root.resolve()
    existing = current(root)
    if existing is not None and not writer:
        yield existing
        return
    journal = _journal(root)
    view, promote = _view(root, journal)
    if writer:
        if journal is not None:
            if journal.state == "committed":
                _sync(root / JOURNAL)
                _sync(root)
            _recover(root, journal, promote=promote)
            view = replace(view, hidden=frozenset())
        clean_staging(root)
    token = _VIEWS.set({**_VIEWS.get(), root: view})
    try:
        yield view
    finally:
        _VIEWS.reset(token)


@dataclass(frozen=True)
class Recovery:
    journal: State | None
    rolled_back_entries: int
    next_index: Literal["removed", "promoted"] | None
    abandoned_entries: int


def reconcile(root: Path) -> Recovery:
    """Repair a readable journal whose normal index binding may have failed."""
    root = root.resolve()
    journal = _journal(root)
    if journal is None:
        return Recovery(None, 0, None, clean_staging(root))
    promote = False
    if journal.state == "committed":
        try:
            _, promote = _committed_index(root, journal, reconcile=True)
        except (OSError, ValueError) as error:
            _invalid(root, error, INDEX)
    try:
        next_index = entry_mode(root / NEXT_INDEX)
        if journal.state == "committed":
            _sync(root / JOURNAL)
            _sync(root)
        rolled_back = _recover(root, journal, promote=promote)
    except ValueError as error:
        _invalid(root, error, JOURNAL)
    except OSError as error:
        failed = Path(error.filename) if error.filename is not None else root
        restore = str(failed.relative_to(root)) if root in failed.parents else JOURNAL
        _invalid(root, error, restore)
    return Recovery(
        journal.state,
        rolled_back,
        "promoted" if promote else "removed" if next_index is not None else None,
        clean_staging(root),
    )


def _sync(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _sync_tree(path: Path) -> None:
    if path.is_symlink():
        return
    if path.is_dir():
        for child in path.iterdir():
            _sync_tree(child)
    _sync(path)


def _sync_parents(path: Path, root: Path) -> None:
    for parent in path.parents:
        if parent == root:
            break
        if parent.is_dir():
            _sync(parent)


def _recover(root: Path, journal: Journal, *, promote: bool) -> int:
    rolled_back = 0
    if journal.state == "prepared":
        targets = [(entry, entry.target(root)) for entry in journal.entries]
        for entry, target in targets:
            rolled_back += entry_mode(target) is not None
            if entry.pool == "data":
                _forget_data_verification(target)
            if target.is_dir() and not target.is_symlink():
                remove_tree(target)
            else:
                target.unlink(missing_ok=True)
            _sync_parents(target, root)
        (root / NEXT_INDEX).unlink(missing_ok=True)
    elif promote:
        (root / NEXT_INDEX).replace(root / INDEX)
        _sync(root / INDEX)
    else:
        _sync(root / INDEX)
        (root / NEXT_INDEX).unlink(missing_ok=True)
    _sync(root)
    (root / JOURNAL).unlink()
    _sync(root)
    return rolled_back


@contextmanager
def staging(root: Path) -> Iterator[Path]:
    """Create a workspace while shared, retaining its live lock between phases."""
    tmp = root / "tmp"
    tmp.mkdir(exist_ok=True)
    if tmp.is_symlink():
        raise ValueError(f"{tmp} is not a real directory")
    directory = Path(tempfile.mkdtemp(prefix=_STAGE_PREFIX, dir=tmp))
    try:
        with (directory / "live").open("xb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                yield directory
            finally:
                with suppress(OSError):
                    remove_tree(directory)
    finally:
        with suppress(OSError):
            directory.rmdir()


def clean_staging(root: Path) -> int:
    """Remove only staging directories whose live lock can be acquired immediately."""
    removed = 0
    tmp = root / "tmp"
    if tmp.is_dir() and not tmp.is_symlink():
        for entry in tmp.iterdir():
            if entry.is_symlink() or not entry.is_dir():
                continue
            try:
                fd = os.open(
                    entry / "live",
                    os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
                )
            except FileNotFoundError:
                # An interrupted creation can leave the workspace before its live file.
                if entry.name.startswith(_STAGE_PREFIX):
                    remove_tree(entry)
                    removed += 1
                continue
            except OSError as error:
                if error.errno == errno.ELOOP:
                    continue
                raise
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    continue
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                remove_tree(entry)
                removed += 1
            finally:
                os.close(fd)
    # Exclusive holders also clean verification scratch left by an interrupted start.
    for name in (
        "components",
        "data",
        "schemas",
        "specs",
        "changes",
        "runs",
        "sources",
    ):
        directory = root / name
        prefixes = (
            (REMOVAL_PREFIX, VERIFICATION_TEMP_PREFIX)
            if name == "data"
            else (REMOVAL_PREFIX,)
        )
        removed += _clean_hidden(directory, prefixes)
        if (
            name in ("runs", "schemas")
            and directory.is_dir()
            and not directory.is_symlink()
        ):
            for child in directory.iterdir():
                removed += _clean_hidden(child, (REMOVAL_PREFIX,))
    return removed


def _clean_hidden(directory: Path, prefixes: tuple[str, ...]) -> int:
    removed = 0
    mode = entry_mode(directory)
    if mode is not None and stat.S_ISDIR(mode):
        for entry in directory.iterdir():
            if entry.name.startswith(prefixes):
                _delete(entry)
                removed += 1
    return removed


def _delete(path: Path) -> None:
    mode = entry_mode(path)
    if mode is not None:
        if stat.S_ISDIR(mode):
            remove_tree(path)
        else:
            path.unlink()


def discard(target: Path) -> None:
    """Hide a file or tree durably before deleting it."""
    scratch = target.with_name(REMOVAL_PREFIX + secrets.token_hex(16))
    rename_new(target, scratch)
    _sync(target.parent)
    _delete(scratch)


def collect(root: Path, entry: Entry) -> None:
    """Hide a pool entry durably before deleting it."""
    target = entry.target(root)
    if entry.pool == "data":
        _forget_data_verification(target)
    discard(target)


def _forget_data_verification(tree: Path) -> None:
    with suppress(OSError):
        _delete(verification_record(tree))


def publish_one(source: Path, target: Path, root: Path) -> None:
    """Publish one verified object with no index change."""
    target.parent.mkdir(parents=True, exist_ok=True)
    _sync_tree(source)
    rename_new(source, target)
    try:
        _sync_parents(target, root)
        _sync(root)
    except OSError as error:
        _unknown(root, error)


def _unknown(root: Path, error: OSError | Refused) -> NoReturn:
    refuse(
        "install_outcome_unknown",
        f"publishing objects in {root}",
        str(error),
        "run the same install again to recover and report its state",
    )


def _replace_journal(root: Path, source: Path) -> None:
    source.replace(root / JOURNAL)


def publish(
    root: Path,
    workspace: Path,
    entries: Mapping[Entry, Path],
    old_index: bytes | None,
    new_index: bytes | None,
    *,
    journalled: bool = False,
) -> str | None:
    """Commit a staged set under the exclusive hold and return a cleanup notice."""
    for entry in entries:
        target = entry.target(root)
        if entry_mode(target) is not None:
            raise FileExistsError(str(target))
    if not entries and old_index == new_index:
        return None
    if len(entries) == 1 and old_index == new_index and not journalled:
        entry, source = next(iter(entries.items()))
        publish_one(source, entry.target(root), root)
        return None

    new_index = EMPTY_INDEX if new_index is None else new_index
    journal = Journal(
        "prepared", _digest(old_index), sha256_text(new_index), tuple(sorted(entries))
    )
    prepared = workspace / "prepared.json"
    committed = workspace / "committed.json"
    next_index = workspace / NEXT_INDEX
    prepared.write_bytes(journal.to_bytes())
    committed.write_bytes(replace(journal, state="committed").to_bytes())
    next_index.write_bytes(new_index)
    _sync(prepared)
    try:
        _replace_journal(root, prepared)
        _sync(root / JOURNAL)
        _sync(root)
        for entry in journal.entries:
            target = entry.target(root)
            target.parent.mkdir(parents=True, exist_ok=True)
            rename_new(entries[entry], target)
            _sync_tree(target)
            _sync_parents(target, root)
        next_index.replace(root / NEXT_INDEX)
        _sync(root / NEXT_INDEX)
        _sync(root)
        _sync(committed)
    except (OSError, Refused):
        with suppress(OSError):
            if not prepared.exists():
                _recover(root, journal, promote=False)
        raise

    try:
        _replace_journal(root, committed)
    except (OSError, Refused) as error:
        # An error after the rename cannot be classified from the index bytes.
        if not committed.exists():
            _unknown(root, error)
        with suppress(OSError):
            _recover(root, journal, promote=False)
        raise
    try:
        _sync(root / JOURNAL)
        _sync(root)
    except OSError as error:
        _unknown(root, error)
    try:
        _recover(root, replace(journal, state="committed"), promote=True)
    except OSError:
        return CLEANUP_PENDING
    return None


def revalidate_index(root: Path, before: View, after: View) -> None:
    if before.index_bytes(root) != after.index_bytes(root):
        changed(root, "index.json changed during staging")


def changed(root: Path, why: str) -> NoReturn:
    refuse(
        "experiment_changed",
        f"publishing staged objects in {root}",
        why,
        "run the command again against the current experiment",
    )
